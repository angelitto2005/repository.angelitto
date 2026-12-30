#pragma once

#include "plan.h"

#include <cstdint>
#include <functional>
#include <map>
#include <memory>
#include <string>
#include <vector>

namespace engine
{

struct ProviderStat
{
  int64_t articles = 0;
  int64_t missing = 0;
  int64_t errors = 0;
  int64_t bytes = 0;
  double seconds = 0;
  int64_t latency_count = 0;
  double latency_seconds = 0;
};

struct CachedArticle
{
  int part = 0;
  int index = 0;
  std::vector<uint8_t> data;
};

struct StreamStats
{
  int64_t articles = 0;
  int64_t missing = 0;
  int64_t bytes = 0;
  int64_t side_bytes = 0;
  int64_t side_reads = 0;
  int64_t side_articles = 0;
  int64_t side_decoded_bytes = 0;
  double article_seconds = 0;
  std::map<std::string, ProviderStat> providers;
  int64_t cancellations = 0;
  int64_t hedges = 0;
  std::vector<int64_t> part_sizes;
  int64_t cues_offset = -1;
  std::vector<CachedArticle> head_articles;
  std::vector<CachedArticle> tail_articles;
};

using StatsSink = std::function<void(const Plan&, const StreamStats&)>;
using PositionSink = std::function<void(int64_t offset)>;

class Stream
{
public:
  explicit Stream(std::shared_ptr<const Plan> plan);
  ~Stream();

  Stream(const Stream&) = delete;
  Stream& operator=(const Stream&) = delete;

  // Learned layout from an earlier open of the same release (part sizes and
  // MKV Cues offset). Call before Start.
  void ApplyHints(const std::vector<int64_t>& part_sizes, int64_t cues_offset);
  bool Start(std::string& error);
  bool Usable() const;
  void PrimeFirstArticle(std::vector<uint8_t> data);
  void PrimeArticle(int index, std::vector<uint8_t> data);
  void PrimeArticleAt(int part, int index, std::vector<uint8_t> data);
  void SetStatsSink(StatsSink sink);
  void SetPositionSink(PositionSink sink);
  void SetSideLimit(int limit);
  void TrimSidePools();
  void Close();
  int64_t Length() const;
  int64_t Read(int64_t offset, uint8_t* dest, size_t size, bool lead = true);
  StreamStats Stats() const;
  std::string LastError() const;

private:
  class Impl;
  std::shared_ptr<Impl> impl_;
};

}  // namespace engine
