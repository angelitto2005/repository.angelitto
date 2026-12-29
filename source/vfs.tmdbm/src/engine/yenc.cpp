#include "yenc.h"

#include "common.h"

#include <algorithm>
#include <cstring>

#if defined(__SSE2__) || defined(_M_X64) || (defined(_M_IX86_FP) && _M_IX86_FP >= 2)
#include <emmintrin.h>
#define YENC_SSE2 1
#endif

#if defined(__ANDROID__) || ((defined(__arm__) || defined(__aarch64__)) && defined(__linux__) && defined(__ARM_NEON))
#define YENC_NEON 1
// NEON decode lives in its own translation unit, built with -mfpu=neon and
// entered only when the CPU reports NEON support.
namespace engine
{
bool YencNeonAvailable();
size_t YencNeonClean(const uint8_t* source, size_t count, uint8_t* target);
}
#endif

namespace engine
{

namespace
{
const char kBegin[] = "=ybegin";
const char kPart[] = "=ypart";
const char kEnd[] = "=yend";
constexpr size_t kFlushBytes = 32 * 1024;

size_t FindBytes(const std::vector<uint8_t>& data, size_t from, const char* needle)
{
  const size_t length = std::strlen(needle);
  if (from >= data.size() || length > data.size() - from)
    return std::string::npos;
  const auto found = std::search(data.begin() + static_cast<std::ptrdiff_t>(from), data.end(),
                                 needle, needle + length);
  if (found == data.end())
    return std::string::npos;
  return static_cast<size_t>(found - data.begin());
}

size_t FindLast(const std::vector<uint8_t>& data, const char* needle)
{
  const size_t length = std::strlen(needle);
  if (length > data.size())
    return std::string::npos;
  for (size_t position = data.size() - length + 1; position-- > 0;)
    if (std::memcmp(data.data() + position, needle, length) == 0)
      return position;
  return std::string::npos;
}

std::string LineAt(const std::vector<uint8_t>& data, size_t start)
{
  if (start >= data.size())
    return std::string();
  size_t end = start;
  while (end < data.size() && data[end] != '\n')
    ++end;
  std::string line(reinterpret_cast<const char*>(data.data() + start), end - start);
  if (!line.empty() && line.back() == '\r')
    line.pop_back();
  return line;
}

void ParseHeader(const std::string& line, int64_t& size, int64_t& begin, int64_t& end,
                 std::string& part_crc, std::string& file_crc)
{
  size_t position = 0;
  while (position < line.size())
  {
    while (position < line.size() && (line[position] == ' ' || line[position] == '\t'))
      ++position;
    const size_t start = position;
    while (position < line.size() && line[position] != ' ' && line[position] != '\t')
      ++position;
    const std::string token = line.substr(start, position - start);
    const size_t equals = token.find('=');
    if (equals == std::string::npos)
      continue;
    const std::string key = Lower(token.substr(0, equals));
    const std::string value = token.substr(equals + 1);
    auto number = [&value](int64_t& target)
    {
      try
      {
        size_t used = 0;
        const long long parsed = std::stoll(value, &used);
        if (used == value.size())
          target = parsed;
      }
      catch (...)
      {
      }
    };
    if (key == "size")
      number(size);
    else if (key == "begin")
    {
      number(begin);
      if (begin > 0)
        --begin;
    }
    else if (key == "end")
      number(end);
    else if (key == "pcrc32")
      part_crc = value;
    else if (key == "crc32")
      file_crc = value;
  }
}

std::string StripName(const std::string& line)
{
  size_t at = line.find(" name=");
  if (at == std::string::npos && line.rfind("name=", 0) == 0)
    at = 0;
  return at == std::string::npos ? line : line.substr(0, at);
}

void DecodeSpan(const uint8_t* source, size_t size, std::vector<uint8_t>& out, bool neon)
{
  (void)neon;
  const size_t before = out.size();
  out.resize(before + size);
  uint8_t* target = out.data() + before;
  size_t written = 0;
  size_t index = 0;
  while (index < size)
  {
#if defined(YENC_SSE2)
    // SIMD fast path: a 16-byte run without CR, LF or '=' decodes to 16 plain
    // bytes (value - 42). Idea borrowed from vfs.lucent (GPL), used with permission.
    while (size - index >= 16)
    {
      const __m128i chunk = _mm_loadu_si128(
          reinterpret_cast<const __m128i*>(source + index));
      const __m128i special = _mm_or_si128(
          _mm_or_si128(_mm_cmpeq_epi8(chunk, _mm_set1_epi8('\r')),
                       _mm_cmpeq_epi8(chunk, _mm_set1_epi8('\n'))),
          _mm_cmpeq_epi8(chunk, _mm_set1_epi8('=')));
      if (_mm_movemask_epi8(special) != 0)
        break;
      _mm_storeu_si128(reinterpret_cast<__m128i*>(target + written),
                       _mm_sub_epi8(chunk, _mm_set1_epi8(42)));
      index += 16;
      written += 16;
    }
#elif defined(YENC_NEON)
    if (neon && size - index >= 16)
    {
      const size_t used = YencNeonClean(source + index, size - index, target + written);
      if (used)
      {
        index += used;
        written += used;
        continue;
      }
    }
#endif
    if (index >= size)
      break;
    const uint8_t value = source[index];
    if (value == '\r' || value == '\n')
      ++index;
    else if (value == '=')
    {
      if (index + 1 < size)
        target[written++] = static_cast<uint8_t>(source[++index] - 106);
      ++index;
    }
    else
    {
      target[written++] = static_cast<uint8_t>(value - 42);
      ++index;
    }
  }
  out.resize(before + written);
}
}  // namespace

YencStreamDecoder::YencStreamDecoder(MetaFn on_meta, DataFn on_data)
  : meta_fn_(std::move(on_meta)), data_fn_(std::move(on_data))
{
}

bool YencStreamDecoder::Feed(const uint8_t* data, size_t size)
{
  if (failed_ || finished_)
    return !failed_;
  size_t position = 0;
  while (position < size)
  {
    const void* found = std::memchr(data + position, '\n', size - position);
    if (!found)
    {
      line_.append(reinterpret_cast<const char*>(data + position), size - position);
      if (line_.size() > 256 * 1024)
      {
        failed_ = true;
        error_ = "yEnc line too long";
        stage_ = Stage::Failed;
      }
      break;
    }
    const size_t end = static_cast<const uint8_t*>(found) - data;
    line_.append(reinterpret_cast<const char*>(data + position), end - position);
    position = end + 1;
    if (!line_.empty() && line_.back() == '\r')
      line_.pop_back();
    std::string line;
    line.swap(line_);
    ProcessLine(line);
    if (failed_)
      break;
  }
  return !failed_;
}

void YencStreamDecoder::ProcessLine(const std::string& line)
{
  if (stage_ == Stage::Header)
  {
    const size_t at = line.find(kBegin);
    if (at == std::string::npos)
    {
      if (Trim(line).empty())
        return;
      failed_ = true;
      error_ = "no =ybegin in this article";
      stage_ = Stage::Failed;
      return;
    }
    int64_t size = 0;
    int64_t begin = 0;
    int64_t end = 0;
    std::string ignored_part;
    std::string ignored_file;
    ParseHeader(StripName(line.substr(at)), size, begin, end, ignored_part, ignored_file);
    meta_.file_size = size;
    meta_.part_begin = 0;
    meta_.part_end = 0;
    meta_.has_part = false;
    saw_begin_ = true;
    stage_ = Stage::AfterBegin;
    return;
  }
  if (stage_ == Stage::AfterBegin)
  {
    if (line.compare(0, 6, kPart) == 0)
    {
      int64_t size = 0;
      int64_t begin = 0;
      int64_t end = 0;
      std::string ignored_part;
      std::string ignored_file;
      ParseHeader(line, size, begin, end, ignored_part, ignored_file);
      meta_.part_begin = begin;
      meta_.part_end = end;
      meta_.has_part = true;
      stage_ = Stage::Body;
      if (meta_fn_)
        meta_fn_(meta_);
      return;
    }
    stage_ = Stage::Body;
    if (meta_fn_)
      meta_fn_(meta_);
    // fall through: this line is the first body line
  }
  if (stage_ == Stage::Body)
  {
    if (line.compare(0, 5, kEnd) == 0)
    {
      int64_t ignored_size = 0;
      int64_t ignored_begin = 0;
      int64_t ignored_end = 0;
      ParseHeader(line, ignored_size, ignored_begin, ignored_end, part_crc_, file_crc_);
      Flush();
      stage_ = Stage::Footer;
      return;
    }
    DecodeBodyLine(line);
    return;
  }
  // Footer: trailing lines are ignored.
}

void YencStreamDecoder::DecodeBodyLine(const std::string& line)
{
  if (line.empty())
    return;
  bool neon = false;
#if defined(YENC_NEON)
  neon = YencNeonAvailable();
#endif
  const size_t before = out_.size();
  DecodeSpan(reinterpret_cast<const uint8_t*>(line.data()), line.size(), out_, neon);
  if (out_.size() > before)
  {
    crc_ = Crc32(out_.data() + before, out_.size() - before, crc_);
    written_ += static_cast<int64_t>(out_.size() - before);
  }
  if (out_.size() >= kFlushBytes)
    Flush();
}

void YencStreamDecoder::Flush()
{
  if (out_.empty())
    return;
  if (data_fn_)
    data_fn_(out_.data(), out_.size());
  out_.clear();
}

YencResult YencStreamDecoder::Finish()
{
  YencResult result;
  if (!failed_ && !line_.empty())
  {
    std::string line;
    line.swap(line_);
    if (!line.empty() && line.back() == '\r')
      line.pop_back();
    ProcessLine(line);
  }
  if (stage_ == Stage::Footer)
    Flush();
  if (failed_)
  {
    result.error = error_;
    return result;
  }
  if (!saw_begin_)
  {
    result.error = "no =ybegin in this article";
    return result;
  }
  if (stage_ != Stage::Footer)
  {
    result.error = "truncated yEnc article";
    return result;
  }
  const int64_t expected = meta_.part_size();
  if (expected <= 0)
  {
    result.error = "bad yEnc layout";
    return result;
  }
  if (written_ != expected)
  {
    result.error = "short yEnc payload (" + std::to_string(written_) + "/" +
                   std::to_string(expected) + ")";
    return result;
  }
  result.begin = meta_.has_part ? meta_.part_begin : 0;
  result.part_end = meta_.has_part ? meta_.part_end : written_;
  result.size = meta_.file_size > 0 ? meta_.file_size : result.part_end;
  const std::string& wanted = meta_.has_part ? part_crc_ : file_crc_;
  if (!wanted.empty())
  {
    try
    {
      const uint32_t expected_crc = static_cast<uint32_t>(std::stoul(wanted, nullptr, 16));
      result.crc_ok = crc_ == expected_crc;
    }
    catch (...)
    {
      result.crc_ok = true;
    }
  }
  result.ok = true;
  return result;
}

YencResult YencDecode(const std::vector<uint8_t>& article)
{
  YencResult result;
  if (article.empty())
  {
    result.error = "empty article";
    return result;
  }
  const size_t begin_at = FindBytes(article, 0, kBegin);
  if (begin_at == std::string::npos)
  {
    result.error = "no =ybegin in this article";
    return result;
  }
  size_t line_end = begin_at;
  while (line_end < article.size() && article[line_end] != '\n')
    ++line_end;
  if (line_end >= article.size())
  {
    result.error = "truncated =ybegin";
    return result;
  }
  const std::string begin_line = StripName(LineAt(article, begin_at));
  int64_t total_size = 0;
  int64_t ignored_begin = 0;
  int64_t ignored_end = 0;
  std::string ignored_crc;
  std::string ignored_file_crc;
  ParseHeader(begin_line, total_size, ignored_begin, ignored_end, ignored_crc, ignored_file_crc);

  size_t position = line_end + 1;
  int64_t part_begin = 0;
  int64_t part_end = 0;
  bool has_part = false;
  if (position + 6 <= article.size() &&
      std::memcmp(article.data() + position, kPart, 6) == 0)
  {
    has_part = true;
    size_t part_line_end = position;
    while (part_line_end < article.size() && article[part_line_end] != '\n')
      ++part_line_end;
    if (part_line_end >= article.size())
    {
      result.error = "truncated =ypart";
      return result;
    }
    ParseHeader(LineAt(article, position), ignored_begin, part_begin, part_end, ignored_crc,
                ignored_file_crc);
    position = part_line_end + 1;
  }

  const size_t end_at = FindLast(article, kEnd);
  std::string part_crc;
  std::string file_crc;
  if (end_at != std::string::npos)
  {
    const std::string end_line = LineAt(article, end_at);
    int64_t ignored = 0;
    ParseHeader(end_line, ignored, ignored_begin, ignored_end, part_crc, file_crc);
  }

  const size_t body_end = end_at == std::string::npos ? article.size() : end_at;
  if (body_end <= position)
  {
    result.error = "no payload";
    return result;
  }
  bool neon = false;
#if defined(YENC_NEON)
  neon = YencNeonAvailable();
#endif
  DecodeSpan(article.data() + position, body_end - position, result.data, neon);
  if (result.data.empty())
  {
    result.error = "no payload";
    return result;
  }

  result.begin = has_part ? part_begin : 0;
  result.part_end = has_part ? part_end : static_cast<int64_t>(result.data.size());
  result.size = total_size > 0 ? total_size : result.part_end;

  const std::string& wanted = has_part ? part_crc : file_crc;
  if (!wanted.empty())
  {
    try
    {
      const uint32_t expected = static_cast<uint32_t>(std::stoul(wanted, nullptr, 16));
      result.crc_ok = Crc32(result.data.data(), result.data.size()) == expected;
    }
    catch (...)
    {
      result.crc_ok = true;
    }
  }
  result.ok = true;
  return result;
}

}  // namespace engine
