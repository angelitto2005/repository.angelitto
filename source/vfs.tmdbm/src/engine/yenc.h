#pragma once

#include <cstdint>
#include <functional>
#include <string>
#include <vector>

namespace engine
{

struct YencResult
{
  bool ok = false;
  std::string error;
  std::vector<uint8_t> data;
  int64_t begin = 0;
  int64_t size = 0;
  int64_t part_end = 0;
  bool crc_ok = true;
};

struct YencMeta
{
  int64_t file_size = 0;   // =ybegin size
  int64_t part_begin = 0;  // 0-based decoded offset of this part
  int64_t part_end = 0;    // exclusive decoded end
  bool has_part = false;

  int64_t part_size() const
  {
    if (has_part && part_end > part_begin)
      return part_end - part_begin;
    return file_size;
  }
};

// Incremental yEnc decoder: decoded bytes are handed to DataFn as they arrive,
// so a reader can start before the article trailer and CRC have been seen.
class YencStreamDecoder
{
public:
  using MetaFn = std::function<void(const YencMeta&)>;
  using DataFn = std::function<void(const uint8_t*, size_t)>;

  YencStreamDecoder(MetaFn on_meta, DataFn on_data);

  // Raw article bytes after NNTP dot-unstuffing. Returns false once failed.
  bool Feed(const uint8_t* data, size_t size);
  // End of the article body: validates length and CRC.
  YencResult Finish();
  bool Failed() const { return failed_; }

private:
  enum class Stage
  {
    Header,
    AfterBegin,
    Body,
    Footer,
    Failed
  };

  void ProcessLine(const std::string& line);
  void DecodeBodyLine(const std::string& line);
  void Flush();

  MetaFn meta_fn_;
  DataFn data_fn_;
  Stage stage_ = Stage::Header;
  std::string line_;
  std::string part_crc_;
  std::string file_crc_;
  YencMeta meta_;
  std::vector<uint8_t> out_;
  uint32_t crc_ = 0;
  int64_t written_ = 0;
  bool saw_begin_ = false;
  bool failed_ = false;
  bool finished_ = false;
  std::string error_;
};

YencResult YencDecode(const std::vector<uint8_t>& article);

}  // namespace engine
