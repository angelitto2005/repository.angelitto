#include "engine/common.h"
#include "engine/plan.h"
#include "engine/stream.h"

#include <kodi/AddonBase.h>
#include <kodi/Filesystem.h>
#include <kodi/General.h>
#include <kodi/addon-instance/VFS.h>

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdio>
#include <ctime>
#include <fstream>
#include <iomanip>
#include <map>
#include <memory>
#include <mutex>
#include <string>
#include <sys/types.h>
#include <thread>
#include <vector>

#ifdef __ANDROID__
#include <android/log.h>
#endif

namespace
{
constexpr const char* PROTOCOL = "tmdbm";
constexpr const char* PLAN_FOLDER =
    "special://profile/addon_data/plugin.video.tmdbmovies/usenet-vfs/";
constexpr int CHUNK_SIZE = 256 * 1024;
constexpr int64_t LEAD_AFTER_BYTES = 32 * 1024 * 1024;

struct FileHandle
{
  std::shared_ptr<engine::Stream> stream;
  std::string token;
  int64_t position{0};
  int64_t read_total{0};
  bool side_only{false};
  bool error_logged{false};
  bool cancelled_logged{false};
  bool side_logged{false};
};

void EngineLog(engine::LogLevel level, const char* message)
{
  const ADDON_LOG kodi_level =
      level == engine::LogLevel::Error
          ? ADDON_LOG_ERROR
          : level == engine::LogLevel::Warning ? ADDON_LOG_WARNING : ADDON_LOG_INFO;
#ifdef __ANDROID__
  __android_log_print(ANDROID_LOG_INFO, "vfs.tmdbm-log", "%s", message);
#endif
  kodi::Log(kodi_level, "vfs.tmdbm: %s", message);
}

int HexDigit(char value)
{
  if (value >= '0' && value <= '9')
    return value - '0';
  if (value >= 'a' && value <= 'f')
    return value - 'a' + 10;
  if (value >= 'A' && value <= 'F')
    return value - 'A' + 10;
  return -1;
}

std::string PercentDecode(const std::string& value)
{
  std::string out;
  out.reserve(value.size());
  for (size_t i = 0; i < value.size(); ++i)
  {
    if (value[i] == '%' && i + 2 < value.size())
    {
      const int high = HexDigit(value[i + 1]);
      const int low = HexDigit(value[i + 2]);
      if (high >= 0 && low >= 0)
      {
        out.push_back(static_cast<char>((high << 4) | low));
        i += 2;
        continue;
      }
    }
    out.push_back(value[i]);
  }
  return out;
}

std::string FileName(const kodi::addon::VFSUrl& url)
{
  std::string name = url.GetFilename();
  const size_t options = name.find_first_of("|?");
  if (options != std::string::npos)
    name.resize(options);
  name = PercentDecode(name);
  const size_t slash = name.find_last_of("/\\");
  if (slash != std::string::npos)
    name = name.substr(slash + 1);
  return name;
}

bool ValidToken(const std::string& token)
{
  if (token.size() < 8 || token.size() > 64)
    return false;
  for (char value : token)
    if (!((value >= '0' && value <= '9') || (value >= 'a' && value <= 'f') ||
          (value >= 'A' && value <= 'F')))
      return false;
  return true;
}

std::string PlanPath(const std::string& token)
{
  return kodi::vfs::TranslateSpecialProtocol(PLAN_FOLDER) + token + ".plan";
}

std::string FirstPath(const std::string& token)
{
  return kodi::vfs::TranslateSpecialProtocol(PLAN_FOLDER) + token + ".first";
}

std::string WarmPath(const std::string& token)
{
  return kodi::vfs::TranslateSpecialProtocol(PLAN_FOLDER) + token + ".first2";
}

std::string TailPath(const std::string& token)
{
  return kodi::vfs::TranslateSpecialProtocol(PLAN_FOLDER) + token + ".tail";
}

std::string HintsPath(const std::string& token)
{
  return kodi::vfs::TranslateSpecialProtocol(PLAN_FOLDER) + token + ".hints";
}

std::string ActivePath()
{
  return kodi::vfs::TranslateSpecialProtocol(PLAN_FOLDER) + "active";
}

std::string PosPath(const std::string& token)
{
  return kodi::vfs::TranslateSpecialProtocol(PLAN_FOLDER) + token + ".pos";
}

bool SideRequested(const kodi::addon::VFSUrl& url)
{
  std::string text = url.GetFilename();
  const std::string full = url.GetURL();
  if (!full.empty())
    text += " " + full;
  const std::string low = engine::Lower(text);
  return low.find("side=1") != std::string::npos ||
         low.find("side=true") != std::string::npos ||
         low.find("|side") != std::string::npos ||
         low.find("?side") != std::string::npos;
}

int SideJobs(const kodi::addon::VFSUrl& url)
{
  std::string text = url.GetFilename();
  const std::string full = url.GetURL();
  if (!full.empty())
    text += " " + full;
  const std::string low = engine::Lower(text);
  const size_t mark = low.find("sidejobs=");
  if (mark == std::string::npos)
    return 0;
  size_t pos = mark + 9;
  int value = 0;
  int digits = 0;
  while (pos < low.size() && digits < 3 && low[pos] >= '0' && low[pos] <= '9')
  {
    value = value * 10 + (low[pos] - '0');
    ++pos;
    ++digits;
  }
  if (value < 1)
    return 0;
  return std::min(value, 64);
}

void WritePosition(const std::string& token, int64_t offset)
{
  if (!ValidToken(token))
    return;
  const auto now = std::chrono::system_clock::now().time_since_epoch();
  const long long ms = std::chrono::duration_cast<std::chrono::milliseconds>(now).count();
  std::ofstream out(PosPath(token), std::ios::out | std::ios::trunc);
  if (!out)
    return;
  out << "tmdbm-pos 1 " << offset << " " << ms << "\n";
}

bool ReadTextFile(const std::string& path, std::string& text)
{
  kodi::vfs::CFile file;
  if (!file.OpenFile(path, ADDON_READ_NO_CACHE))
    return false;
  char buffer[64 * 1024];
  text.clear();
  for (;;)
  {
    const ssize_t got = file.Read(buffer, sizeof(buffer));
    if (got < 0)
      return false;
    if (got == 0)
      break;
    text.append(buffer, static_cast<size_t>(got));
  }
  return true;
}

bool LoadFirstArticle(const std::string& token, const engine::Plan& plan,
                      std::vector<uint8_t>& data)
{
  if (plan.parts.empty() || plan.parts[0].articles.empty())
    return false;
  std::string file;
  if (!ReadTextFile(FirstPath(token), file))
    return false;
  char message_id[512] = {0};
  long long length = 0;
  unsigned int crc = 0;
  if (std::sscanf(file.c_str(), "tmdbm-first 1 %511s %lld %x", message_id, &length, &crc) != 3)
    return false;
  const size_t line = file.find('\n');
  if (line == std::string::npos)
    return false;
  const size_t offset = line + 1;
  if (length < 0 || file.size() - offset != static_cast<size_t>(length))
    return false;
  if (plan.parts[0].articles[0] != message_id)
    return false;
  if (plan.parts[0].part_size > 0 && plan.parts[0].part_size != length)
    return false;
  data.assign(reinterpret_cast<const uint8_t*>(file.data() + offset),
              reinterpret_cast<const uint8_t*>(file.data() + file.size()));
  return engine::Crc32(data.data(), data.size()) == crc;
}

struct WarmArticle
{
  int index = 0;
  std::vector<uint8_t> data;
};

bool LoadWarmArticles(const std::string& token, const engine::Plan& plan,
                      std::vector<WarmArticle>& out)
{
  out.clear();
  if (plan.parts.empty() || plan.parts[0].articles.size() < 2)
    return false;
  std::string file;
  if (!ReadTextFile(WarmPath(token), file))
    return false;
  int count = 0;
  long long total = 0;
  if (std::sscanf(file.c_str(), "tmdbm-warm 1 %d %lld", &count, &total) != 2)
    return false;
  size_t offset = file.find('\n');
  if (offset == std::string::npos)
    return false;
  ++offset;
  if (count < 1 || count > 32 || total <= 0)
    return false;

  struct Entry
  {
    int index = 0;
    long long length = 0;
    unsigned int crc = 0;
  };
  std::vector<Entry> entries;
  entries.reserve(static_cast<size_t>(count));
  size_t sum = 0;
  for (int i = 0; i < count; ++i)
  {
    const size_t line = file.find('\n', offset);
    if (line == std::string::npos)
      return false;
    const std::string text = file.substr(offset, line - offset);
    char message_id[512] = {0};
    Entry entry;
    if (std::sscanf(text.c_str(), "%d %511s %lld %x", &entry.index, message_id,
                    &entry.length, &entry.crc) != 4)
      return false;
    if (entry.index < 1 ||
        static_cast<size_t>(entry.index) >= plan.parts[0].articles.size())
      return false;
    if (plan.parts[0].articles[entry.index] != message_id)
      return false;
    if (entry.length <= 0)
      return false;
    if (plan.parts[0].part_size > 0 && plan.parts[0].part_size != entry.length)
      return false;
    sum += static_cast<size_t>(entry.length);
    entries.push_back(entry);
    offset = line + 1;
  }
  if (static_cast<long long>(sum) != total ||
      file.size() - offset != static_cast<size_t>(total))
    return false;

  size_t position = offset;
  for (const Entry& entry : entries)
  {
    const size_t length = static_cast<size_t>(entry.length);
    if (position + length > file.size())
      return false;
    WarmArticle article;
    article.index = entry.index;
    article.data.assign(reinterpret_cast<const uint8_t*>(file.data() + position),
                        reinterpret_cast<const uint8_t*>(file.data() + position + length));
    if (engine::Crc32(article.data.data(), article.data.size()) != entry.crc)
    {
      out.clear();
      return false;
    }
    position += length;
    out.push_back(std::move(article));
  }
  return true;
}

struct TailArticle
{
  int part = 0;
  int index = 0;
  std::vector<uint8_t> data;
};

bool LoadTailArticles(const std::string& token, const engine::Plan& plan,
                      std::vector<TailArticle>& out)
{
  out.clear();
  if (plan.parts.empty())
    return false;
  std::string file;
  if (!ReadTextFile(TailPath(token), file))
    return false;
  int count = 0;
  long long total = 0;
  if (std::sscanf(file.c_str(), "tmdbm-tail 1 %d %lld", &count, &total) != 2)
    return false;
  size_t offset = file.find('\n');
  if (offset == std::string::npos)
    return false;
  ++offset;
  if (count < 1 || count > 32 || total <= 0 || total > 8 * 1024 * 1024)
    return false;

  struct Entry
  {
    int part = 0;
    int index = 0;
    long long length = 0;
    unsigned int crc = 0;
  };
  std::vector<Entry> entries;
  entries.reserve(static_cast<size_t>(count));
  long long sum = 0;
  for (int i = 0; i < count; ++i)
  {
    const size_t line = file.find('\n', offset);
    if (line == std::string::npos)
      return false;
    const std::string text = file.substr(offset, line - offset);
    char message_id[512] = {0};
    Entry entry;
    if (std::sscanf(text.c_str(), "%d %d %511s %lld %x", &entry.part, &entry.index,
                    message_id, &entry.length, &entry.crc) != 5)
      return false;
    if (entry.part < 0 || static_cast<size_t>(entry.part) >= plan.parts.size())
      return false;
    const engine::PlanPart& part = plan.parts[static_cast<size_t>(entry.part)];
    if (entry.index < 0 || static_cast<size_t>(entry.index) >= part.articles.size())
      return false;
    if (part.articles[static_cast<size_t>(entry.index)] != message_id)
      return false;
    if (entry.length <= 0 || entry.length > 16 * 1024 * 1024)
      return false;
    if (part.part_size > 0 && entry.length > part.part_size)
      return false;
    sum += entry.length;
    entries.push_back(entry);
    offset = line + 1;
  }
  if (sum != total || file.size() - offset != static_cast<size_t>(total))
    return false;

  size_t position = offset;
  for (const Entry& entry : entries)
  {
    const size_t length = static_cast<size_t>(entry.length);
    if (position + length > file.size())
      return false;
    TailArticle article;
    article.part = entry.part;
    article.index = entry.index;
    article.data.assign(reinterpret_cast<const uint8_t*>(file.data() + position),
                        reinterpret_cast<const uint8_t*>(file.data() + position + length));
    if (engine::Crc32(article.data.data(), article.data.size()) != entry.crc)
    {
      out.clear();
      return false;
    }
    position += length;
    out.push_back(std::move(article));
  }
  return true;
}

struct Hints
{
  std::vector<int64_t> part_sizes;
  int64_t cues_offset = -1;
};

bool LoadHints(const std::string& token, const engine::Plan& plan, Hints& hints)
{
  hints = Hints();
  hints.part_sizes.assign(plan.parts.size(), 0);
  std::string file;
  if (!ReadTextFile(HintsPath(token), file))
    return false;
  bool header = false;
  bool any = false;
  size_t start = 0;
  while (start < file.size())
  {
    size_t end = file.find('\n', start);
    if (end == std::string::npos)
      end = file.size();
    std::string line = file.substr(start, end - start);
    start = end + 1;
    if (!line.empty() && line.back() == '\r')
      line.pop_back();
    if (line.empty())
      continue;
    if (!header)
    {
      char digest[128] = {};
      const int fields = std::sscanf(line.c_str(), "tmdbm-hints 1 %127s", digest);
      if (fields != 1)
        return false;
      if (!plan.digest.empty() && plan.digest != digest)
        return false;
      header = true;
      continue;
    }
    int index = 0;
    long long value = 0;
    if (std::sscanf(line.c_str(), "part %d %lld", &index, &value) == 2)
    {
      if (index >= 0 && static_cast<size_t>(index) < hints.part_sizes.size() && value > 0 &&
          value <= 16 * 1024 * 1024)
      {
        hints.part_sizes[static_cast<size_t>(index)] = value;
        any = true;
      }
    }
    else if (std::sscanf(line.c_str(), "cues %lld", &value) == 1)
    {
      if (value > 0 && value < plan.length)
      {
        hints.cues_offset = value;
        any = true;
      }
    }
  }
  return header && any;
}

void WriteHints(const engine::Plan& plan, const engine::StreamStats& stats)
{
  if (plan.token.empty() || (stats.part_sizes.empty() && stats.cues_offset < 0))
    return;
  bool any = stats.cues_offset > 0;
  for (int64_t size : stats.part_sizes)
    if (size > 0)
      any = true;
  if (!any)
    return;
  const std::string path = HintsPath(plan.token);
  const std::string temp = path + ".tmp";
  std::ofstream out(temp, std::ios::out | std::ios::trunc);
  if (!out)
    return;
  out << "tmdbm-hints 1 " << plan.digest << "\n";
  for (size_t index = 0; index < stats.part_sizes.size(); ++index)
    if (stats.part_sizes[index] > 0)
      out << "part " << index << " " << stats.part_sizes[index] << "\n";
  if (stats.cues_offset > 0)
    out << "cues " << stats.cues_offset << "\n";
  out.close();
  if (out)
    std::rename(temp.c_str(), path.c_str());
  else
    std::remove(temp.c_str());
}

void WriteHeadCache(const engine::Plan& plan, const engine::StreamStats& stats)
{
  if (plan.token.empty() || plan.parts.empty() || stats.head_articles.empty())
    return;
  const engine::CachedArticle& first = stats.head_articles.front();
  if (first.part != 0 || first.index != 0 || first.data.empty() ||
      first.data.size() > 16 * 1024 * 1024)
    return;
  const engine::PlanPart& part = plan.parts[0];
  if (part.articles.empty() || part.articles[0].empty())
    return;
  if (part.part_size > 0 && static_cast<int64_t>(first.data.size()) != part.part_size)
    return;
  {
    const std::string path = FirstPath(plan.token);
    const std::string temp = path + ".tmp";
    std::ofstream out(temp, std::ios::out | std::ios::trunc | std::ios::binary);
    if (!out)
      return;
    char crc[16] = {};
    std::snprintf(crc, sizeof(crc), "%08x",
                  engine::Crc32(first.data.data(), first.data.size()));
    out << "tmdbm-first 1 " << part.articles[0] << " " << first.data.size() << " " << crc
        << "\n";
    out.write(reinterpret_cast<const char*>(first.data.data()),
              static_cast<std::streamsize>(first.data.size()));
    out.close();
    if (out)
      std::rename(temp.c_str(), path.c_str());
    else
      std::remove(temp.c_str());
  }
  if (stats.head_articles.size() < 2)
    return;
  std::vector<const engine::CachedArticle*> warm;
  long long total = 0;
  for (size_t i = 1; i < stats.head_articles.size(); ++i)
  {
    const engine::CachedArticle& article = stats.head_articles[i];
    if (article.part != 0 || article.index != static_cast<int>(warm.size()) + 1)
      break;
    if (static_cast<size_t>(article.index) >= part.articles.size() || article.data.empty())
      break;
    if (part.part_size > 0 && static_cast<int64_t>(article.data.size()) != part.part_size)
      break;
    total += static_cast<long long>(article.data.size());
    if (total > 16 * 1024 * 1024 || warm.size() >= 31)
      break;
    warm.push_back(&article);
  }
  if (warm.empty())
    return;
  const std::string path = WarmPath(plan.token);
  const std::string temp = path + ".tmp";
  std::ofstream out(temp, std::ios::out | std::ios::trunc | std::ios::binary);
  if (!out)
    return;
  out << "tmdbm-warm 1 " << warm.size() << " " << total << "\n";
  for (const engine::CachedArticle* article : warm)
  {
    char crc[16] = {};
    std::snprintf(crc, sizeof(crc), "%08x",
                  engine::Crc32(article->data.data(), article->data.size()));
    out << article->index << " " << part.articles[static_cast<size_t>(article->index)] << " "
        << article->data.size() << " " << crc << "\n";
  }
  for (const engine::CachedArticle* article : warm)
    out.write(reinterpret_cast<const char*>(article->data.data()),
              static_cast<std::streamsize>(article->data.size()));
  out.close();
  if (out)
    std::rename(temp.c_str(), path.c_str());
  else
    std::remove(temp.c_str());
}

void WriteTailCache(const engine::Plan& plan, const engine::StreamStats& stats)
{
  if (plan.token.empty() || stats.tail_articles.empty())
    return;
  if (stats.tail_articles.size() > 32)
    return;
  long long total = 0;
  for (const engine::CachedArticle& article : stats.tail_articles)
  {
    if (article.part < 0 || static_cast<size_t>(article.part) >= plan.parts.size())
      return;
    const engine::PlanPart& part = plan.parts[static_cast<size_t>(article.part)];
    if (article.index < 0 || static_cast<size_t>(article.index) >= part.articles.size())
      return;
    if (article.data.empty() || article.data.size() > 16 * 1024 * 1024)
      return;
    total += static_cast<long long>(article.data.size());
  }
  if (total <= 0 || total > 8 * 1024 * 1024)
    return;
  const std::string path = TailPath(plan.token);
  const std::string temp = path + ".tmp";
  std::ofstream out(temp, std::ios::out | std::ios::trunc | std::ios::binary);
  if (!out)
    return;
  out << "tmdbm-tail 1 " << stats.tail_articles.size() << " " << total << "\n";
  for (const engine::CachedArticle& article : stats.tail_articles)
  {
    const engine::PlanPart& part = plan.parts[static_cast<size_t>(article.part)];
    const std::string& message_id = part.articles[static_cast<size_t>(article.index)];
    out << article.part << " " << article.index << " " << message_id << " "
        << article.data.size() << " ";
    char crc[16] = {};
    std::snprintf(crc, sizeof(crc), "%08x", engine::Crc32(article.data.data(), article.data.size()));
    out << crc << "\n";
  }
  for (const engine::CachedArticle& article : stats.tail_articles)
    out.write(reinterpret_cast<const char*>(article.data.data()),
              static_cast<std::streamsize>(article.data.size()));
  out.close();
  if (out)
    std::rename(temp.c_str(), path.c_str());
  else
    std::remove(temp.c_str());
}

bool LoadPlan(const std::string& token, std::shared_ptr<const engine::Plan>& plan,
              std::string& error)
{
  if (!ValidToken(token))
  {
    error = "bad stream token";
    return false;
  }
  const std::string path = PlanPath(token);
  std::string text;
  if (!ReadTextFile(path, text))
  {
    error = "the stream plan is missing";
    return false;
  }
  try
  {
    plan = std::make_shared<const engine::Plan>(engine::Plan::Parse(text));
  }
  catch (const std::exception& exception)
  {
    error = exception.what();
    return false;
  }
  return true;
}

bool UrlAllowed(const kodi::addon::VFSUrl& url)
{
  return url.GetProtocol() == PROTOCOL;
}

constexpr int SESSION_IDLE_SECONDS = 45;
constexpr size_t SESSION_MAX_IDLE = 2;

struct SessionEntry
{
  std::shared_ptr<engine::Stream> stream;
  int refs = 0;
  double last_used = 0;
  FileHandle* lead = nullptr;
};

std::mutex g_session_mutex;
std::map<std::string, std::shared_ptr<SessionEntry>> g_sessions;
std::map<std::string, std::weak_ptr<std::mutex>> g_start_locks;

double NowSeconds()
{
  return std::chrono::duration<double>(
             std::chrono::steady_clock::now().time_since_epoch())
      .count();
}

std::string CleanStatField(const std::string& value)
{
  std::string out = value;
  for (char& ch : out)
  {
    if (ch == '\t' || ch == '\n' || ch == '\r')
      ch = '_';
  }
  return out;
}

void WriteVfsStats(const engine::Plan& plan, const engine::StreamStats& stats)
{
  if (stats.providers.empty())
    return;
  const std::time_t now = std::time(nullptr);
  std::tm local = {};
#ifdef _WIN32
  localtime_s(&local, &now);
#else
  localtime_r(&now, &local);
#endif
  char day[16] = {};
  std::strftime(day, sizeof(day), "%Y-%m-%d", &local);
  const std::string folder = kodi::vfs::TranslateSpecialProtocol(PLAN_FOLDER);
  const std::string path = folder + "vfs_stats_" +
                           std::to_string(static_cast<long long>(NowSeconds() * 1000.0)) +
                           "_" + plan.token + ".log";
  const std::string temp = path + ".tmp";
  std::ofstream out(temp, std::ios::out | std::ios::trunc);
  if (!out)
    return;
  out << "tmdbm-stats 1\n";
  out << "D\t" << day << "\n";
  out << std::fixed << std::setprecision(3);
  for (const auto& item : stats.providers)
  {
    const engine::ProviderStat& stat = item.second;
    out << "P\t" << CleanStatField(item.first) << '\t' << stat.bytes << '\t' << stat.articles
        << '\t' << stat.missing << '\t' << stat.errors << '\t' << stat.latency_count << '\t'
        << stat.latency_seconds << '\t' << stat.seconds << '\n';
  }
  out.close();
  if (out)
    std::rename(temp.c_str(), path.c_str());
  else
    std::remove(temp.c_str());
}

std::shared_ptr<std::mutex> StartLock(const std::string& token)
{
  std::lock_guard<std::mutex> lock(g_session_mutex);
  std::weak_ptr<std::mutex>& slot = g_start_locks[token];
  std::shared_ptr<std::mutex> found = slot.lock();
  if (!found)
  {
    found = std::make_shared<std::mutex>();
    slot = found;
  }
  return found;
}

bool IsOtherPlanActive(const std::string& token)
{
  static std::mutex active_mutex;
  static std::string active;
  static double checked = 0;
  std::lock_guard<std::mutex> lock(active_mutex);
  const double now = NowSeconds();
  if (now - checked >= 0.5)
  {
    checked = now;
    active.clear();
    std::string text;
    if (ReadTextFile(ActivePath(), text))
    {
      const size_t line = text.find('\n');
      if (line != std::string::npos && text.compare(0, line, "tmdbm-active 1") == 0)
      {
        const size_t end = text.find('\n', line + 1);
        const std::string value =
            text.substr(line + 1,
                        end == std::string::npos ? std::string::npos : end - line - 1);
        if (ValidToken(value))
          active = value;
      }
    }
    if (!active.empty() && !kodi::vfs::FileExists(PlanPath(active)))
      active.clear();
  }
  return !active.empty() && active != token;
}

void CloseOtherSessions(const std::string& keep)
{
  std::vector<std::shared_ptr<engine::Stream>> closing;
  {
    std::lock_guard<std::mutex> lock(g_session_mutex);
    for (auto it = g_sessions.begin(); it != g_sessions.end();)
    {
      if (it->first != keep && it->second->refs <= 0)
      {
        closing.push_back(it->second->stream);
        it = g_sessions.erase(it);
      }
      else
        ++it;
    }
  }
  for (auto& stream : closing)
  {
    engine::Trace("closing a warm usenet stream for a new release");
    std::thread([stream]() { stream->Close(); }).detach();
  }
}

std::shared_ptr<engine::Stream> AcquireExistingStream(const std::string& token)
{
  std::lock_guard<std::mutex> lock(g_session_mutex);
  auto found = g_sessions.find(token);
  if (found != g_sessions.end() && found->second->stream && found->second->stream->Usable())
  {
    ++found->second->refs;
    found->second->last_used = NowSeconds();
    return found->second->stream;
  }
  return nullptr;
}

std::shared_ptr<engine::Stream> AcquireStream(const std::string& token,
                                              const std::shared_ptr<const engine::Plan>& plan,
                                              bool& reused, std::string& error)
{
  auto serial = StartLock(token);
  std::lock_guard<std::mutex> guard(*serial);
  {
    std::lock_guard<std::mutex> lock(g_session_mutex);
    auto found = g_sessions.find(token);
    if (found != g_sessions.end())
    {
      if (found->second->stream && found->second->stream->Usable())
      {
        ++found->second->refs;
        found->second->last_used = NowSeconds();
        reused = true;
        return found->second->stream;
      }
      g_sessions.erase(found);
    }
  }

  reused = false;
  CloseOtherSessions(token);
  auto stream = std::make_shared<engine::Stream>(plan);
  stream->SetStatsSink([](const engine::Plan& plan, const engine::StreamStats& stats) {
    WriteVfsStats(plan, stats);
    WriteHints(plan, stats);
    WriteHeadCache(plan, stats);
    WriteTailCache(plan, stats);
  });
  stream->SetPositionSink([token](int64_t offset) { WritePosition(token, offset); });
  Hints hints;
  if (LoadHints(token, *plan, hints))
  {
    stream->ApplyHints(hints.part_sizes, hints.cues_offset);
    kodi::Log(ADDON_LOG_INFO, "vfs.tmdbm: hints loaded for %s (%d part size(s), cues %lld)",
              token.c_str(), static_cast<int>(plan->parts.size()),
              static_cast<long long>(hints.cues_offset));
  }
  std::vector<uint8_t> first;
  if (LoadFirstArticle(token, *plan, first))
  {
    stream->PrimeFirstArticle(std::move(first));
    kodi::Log(ADDON_LOG_INFO, "vfs.tmdbm: the first article came from the plan cache");
    std::vector<WarmArticle> warm;
    if (LoadWarmArticles(token, *plan, warm))
    {
      for (WarmArticle& article : warm)
        stream->PrimeArticle(article.index, std::move(article.data));
      kodi::Log(ADDON_LOG_INFO, "vfs.tmdbm: %d warm articles came from the plan cache",
                static_cast<int>(warm.size()));
    }
  }
  std::vector<TailArticle> tail;
  if (LoadTailArticles(token, *plan, tail))
  {
    for (TailArticle& article : tail)
      stream->PrimeArticleAt(article.part, article.index, std::move(article.data));
    kodi::Log(ADDON_LOG_INFO, "vfs.tmdbm: %d mkv index article(s) came from the plan cache",
              static_cast<int>(tail.size()));
  }
  if (!stream->Start(error))
    return nullptr;
  auto entry = std::make_shared<SessionEntry>();
  entry->stream = stream;
  entry->refs = 1;
  entry->last_used = NowSeconds();
  {
    std::lock_guard<std::mutex> lock(g_session_mutex);
    g_sessions[token] = entry;
  }
  return stream;
}

void CloseIdleSessions()
{
  std::vector<std::shared_ptr<engine::Stream>> closing;
  const double now = NowSeconds();
  {
    std::lock_guard<std::mutex> lock(g_session_mutex);
    for (auto it = g_sessions.begin(); it != g_sessions.end();)
    {
      if (it->second->refs <= 0 && now - it->second->last_used > SESSION_IDLE_SECONDS)
      {
        closing.push_back(it->second->stream);
        it = g_sessions.erase(it);
      }
      else
        ++it;
    }
    for (;;)
    {
      size_t idle = 0;
      auto oldest = g_sessions.end();
      for (auto it = g_sessions.begin(); it != g_sessions.end(); ++it)
      {
        if (it->second->refs > 0)
          continue;
        ++idle;
        if (oldest == g_sessions.end() || it->second->last_used < oldest->second->last_used)
          oldest = it;
      }
      if (idle <= SESSION_MAX_IDLE || oldest == g_sessions.end())
        break;
      closing.push_back(oldest->second->stream);
      g_sessions.erase(oldest);
    }
  }
  for (auto& stream : closing)
  {
    engine::Trace("closing an idle usenet stream");
    stream->Close();
  }
}

void CloseAllSessions()
{
  std::vector<std::shared_ptr<engine::Stream>> closing;
  {
    std::lock_guard<std::mutex> lock(g_session_mutex);
    for (auto& item : g_sessions)
      closing.push_back(item.second->stream);
    g_sessions.clear();
    g_start_locks.clear();
  }
  for (auto& stream : closing)
    stream->Close();
}

std::string PlanName(const engine::Plan& plan)
{
  const size_t slash = plan.name.find_last_of("/\\");
  return slash == std::string::npos ? plan.name : plan.name.substr(slash + 1);
}

bool MatchesPlan(const kodi::addon::VFSUrl& url, const engine::Plan& plan)
{
  const std::string name = FileName(url);
  const std::string wanted = PlanName(plan);
  if (name.empty() || wanted.empty())
    return false;
  return engine::Lower(name) == engine::Lower(wanted);
}
}  // namespace

class ATTR_DLL_LOCAL CUsenetVFS : public kodi::addon::CInstanceVFS
{
public:
  explicit CUsenetVFS(const kodi::addon::IInstanceInfo& instance) : CInstanceVFS(instance)
  {
    reaper_ = std::thread([this]() { ReapLoop(); });
  }

  ~CUsenetVFS() override
  {
    stopping_.store(true);
    reap_cv_.notify_all();
    if (reaper_.joinable())
      reaper_.join();
    CloseAllSessions();
  }

  kodi::addon::VFSFileHandle Open(const kodi::addon::VFSUrl& url) override
  {
    if (!UrlAllowed(url))
      return nullptr;
    const std::string token = url.GetHostname();
    std::shared_ptr<const engine::Plan> plan;
    std::string error;
    if (!LoadPlan(token, plan, error))
    {
      kodi::Log(ADDON_LOG_ERROR, "vfs.tmdbm: cannot open %s: %s", token.c_str(),
                error.c_str());
      return nullptr;
    }
    if (!MatchesPlan(url, *plan))
      return nullptr;
    if (IsOtherPlanActive(token))
    {
      kodi::Log(ADDON_LOG_INFO, "vfs.tmdbm: ignoring %s: another source is playing",
                token.c_str());
      return nullptr;
    }
    bool reused = false;
    const bool side = SideRequested(url);
    std::shared_ptr<engine::Stream> stream;
    if (side)
    {
      stream = AcquireExistingStream(token);
      if (!stream)
      {
        kodi::Log(ADDON_LOG_INFO,
                  "vfs.tmdbm: side reader ignored for %s: no stream is open", token.c_str());
        return nullptr;
      }
      reused = true;
    }
    else
    {
      stream = AcquireStream(token, plan, reused, error);
    }
    if (!stream)
    {
      kodi::Log(ADDON_LOG_ERROR, "vfs.tmdbm: cannot start %s: %s", token.c_str(),
                error.c_str());
      return nullptr;
    }
    const std::string name = FileName(url);
    kodi::Log(ADDON_LOG_INFO, "vfs.tmdbm: open %s (%s, %.1f MB, %d part(s))",
              token.c_str(), (name.empty() ? plan->name : name).c_str(),
              static_cast<double>(plan->length) / 1048576.0,
              static_cast<int>(plan->parts.size()));
    if (reused)
      kodi::Log(ADDON_LOG_INFO, "vfs.tmdbm: reusing the warm stream for %s", token.c_str());
    auto* handle = new FileHandle();
    handle->stream = stream;
    handle->token = token;
    handle->side_only = side;
    if (side)
    {
      const int jobs = SideJobs(url);
      if (jobs > 0)
        stream->SetSideLimit(jobs);
      kodi::Log(ADDON_LOG_INFO, "vfs.tmdbm: side reader attached to %s (parallel reads %d)",
                token.c_str(), jobs > 0 ? jobs : 0);
    }
    {
      std::lock_guard<std::mutex> lock(g_session_mutex);
      auto found = g_sessions.find(token);
      if (found != g_sessions.end() && found->second->stream == stream &&
          !found->second->lead)
        found->second->lead = handle;
    }
    return handle;
  }

  bool Close(kodi::addon::VFSFileHandle context) override
  {
    auto* handle = static_cast<FileHandle*>(context);
    if (!handle)
      return false;
    engine::Trace("addon close begin");
    std::shared_ptr<engine::Stream> closing;
    {
      std::lock_guard<std::mutex> lock(g_session_mutex);
      auto found = g_sessions.find(handle->token);
      if (found != g_sessions.end() && found->second->stream == handle->stream)
      {
        if (found->second->lead == handle)
          found->second->lead = nullptr;
        if (found->second->refs > 0)
          --found->second->refs;
        found->second->last_used = NowSeconds();
        if (found->second->refs <= 0)
        {
          // The player stopped: free the connections now. Reopening still
          // starts fast from the plan cache.
          closing = found->second->stream;
          g_sessions.erase(found);
        }
      }
    }
    if (closing)
    {
      engine::Trace("closing the usenet stream after the last handle");
      std::thread([closing]() { closing->Close(); }).detach();
    }
    else if (handle->side_only && handle->stream)
    {
      handle->stream->TrimSidePools();
    }
    engine::Trace("addon close end");
    delete handle;
    return true;
  }

  ssize_t Read(kodi::addon::VFSFileHandle context, uint8_t* buffer, size_t size) override
  {
    auto* handle = static_cast<FileHandle*>(context);
    if (!handle || !handle->stream)
      return -1;
    if (IsOtherPlanActive(handle->token))
    {
      if (!handle->cancelled_logged)
      {
        handle->cancelled_logged = true;
        kodi::Log(ADDON_LOG_INFO, "vfs.tmdbm: %s cancelled: another source is playing",
                  handle->token.c_str());
      }
      return -1;
    }
    bool lead = true;
    if (handle->side_only)
    {
      // A side reader (subtitle extraction) never takes the lead from the
      // player, no matter how many bytes it has read.
      lead = false;
    }
    else
    {
      std::lock_guard<std::mutex> lock(g_session_mutex);
      auto found = g_sessions.find(handle->token);
      if (found != g_sessions.end() && found->second->stream == handle->stream)
      {
        SessionEntry& entry = *found->second;
        if (!entry.lead ||
            (entry.lead != handle && handle->read_total >= LEAD_AFTER_BYTES))
          entry.lead = handle;
        lead = entry.lead == handle;
      }
    }
    if (!lead && !handle->side_logged)
    {
      handle->side_logged = true;
      kodi::Log(ADDON_LOG_INFO,
                "vfs.tmdbm: extra reader at %.2f GB (for example chapter pictures): "
                "the player's read-ahead stays where it is",
                static_cast<double>(handle->position) / 1073741824.0);
    }
    const int64_t got = handle->stream->Read(handle->position, buffer, size, lead);
    if (got < 0)
    {
      if (!handle->error_logged)
      {
        handle->error_logged = true;
        kodi::Log(ADDON_LOG_ERROR, "vfs.tmdbm: read failed at %.1f MB: %s",
                  static_cast<double>(handle->position) / 1048576.0,
                  handle->stream->LastError().c_str());
      }
      return -1;
    }
    {
      std::lock_guard<std::mutex> lock(g_session_mutex);
      handle->read_total += got;
    }
    handle->position += got;
    return static_cast<ssize_t>(got);
  }

  int64_t Seek(kodi::addon::VFSFileHandle context, int64_t position, int whence) override
  {
    auto* handle = static_cast<FileHandle*>(context);
    if (!handle || !handle->stream)
      return -1;
    if (whence == SEEK_SET)
      handle->position = position;
    else if (whence == SEEK_CUR)
      handle->position += position;
    else if (whence == SEEK_END)
      handle->position = handle->stream->Length() + position;
    else
      return -1;
    if (handle->position < 0)
      handle->position = 0;
    if (handle->position > handle->stream->Length())
      handle->position = handle->stream->Length();
    return handle->position;
  }

  int64_t GetLength(kodi::addon::VFSFileHandle context) override
  {
    auto* handle = static_cast<FileHandle*>(context);
    return handle && handle->stream ? handle->stream->Length() : 0;
  }

  int64_t GetPosition(kodi::addon::VFSFileHandle context) override
  {
    auto* handle = static_cast<FileHandle*>(context);
    return handle ? handle->position : 0;
  }

  int GetChunkSize(kodi::addon::VFSFileHandle context) override { return CHUNK_SIZE; }

  bool IoControlGetSeekPossible(kodi::addon::VFSFileHandle context) override { return true; }

  int Stat(const kodi::addon::VFSUrl& url, kodi::vfs::FileStatus& buffer) override
  {
    if (!UrlAllowed(url))
      return -1;
    std::shared_ptr<const engine::Plan> plan;
    std::string error;
    if (!LoadPlan(url.GetHostname(), plan, error) || !MatchesPlan(url, *plan))
      return -1;
    buffer.SetSize(plan->length);
    buffer.SetAccessTime(0);
    buffer.SetModificationTime(0);
    buffer.SetStatusTime(0);
    buffer.SetIsRegular(true);
    return 0;
  }

  bool Exists(const kodi::addon::VFSUrl& url) override
  {
    if (!UrlAllowed(url))
      return false;
    std::shared_ptr<const engine::Plan> plan;
    std::string error;
    return LoadPlan(url.GetHostname(), plan, error) && MatchesPlan(url, *plan);
  }

private:
  void ReapLoop()
  {
    std::unique_lock<std::mutex> lock(reap_mutex_);
    while (!stopping_.load())
    {
      reap_cv_.wait_for(lock, std::chrono::seconds(5));
      if (stopping_.load())
        break;
      lock.unlock();
      CloseIdleSessions();
      lock.lock();
    }
  }

  std::thread reaper_;
  std::atomic<bool> stopping_{false};
  std::mutex reap_mutex_;
  std::condition_variable reap_cv_;
};

class ATTR_DLL_LOCAL CMyAddon : public kodi::addon::CAddonBase
{
public:
  CMyAddon() { engine::SetLog(&EngineLog); }

  ADDON_STATUS CreateInstance(const kodi::addon::IInstanceInfo& instance,
                              KODI_ADDON_INSTANCE_HDL& hdl) override
  {
    if (!instance.IsType(ADDON_INSTANCE_VFS))
      return ADDON_STATUS_NOT_IMPLEMENTED;
    hdl = new CUsenetVFS(instance);
    return ADDON_STATUS_OK;
  }
};

ADDONCREATOR(CMyAddon)
