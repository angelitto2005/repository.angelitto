#include "stream.h"

#include "common.h"
#include "nntp.h"
#include "transport.h"
#include "yenc.h"

#include <mbedtls/aes.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <cstdio>
#include <cstring>
#include <deque>
#include <list>
#include <mutex>
#include <set>
#include <thread>
#include <unordered_map>
#include <unordered_set>
#include <vector>

namespace engine
{

namespace
{
constexpr int64_t kSeekLogBytes = 16 * 1024 * 1024;
constexpr int64_t kIndexTailBytes = 8 * 1024 * 1024;
constexpr int64_t kHardPrefetchBytes = 96 * 1024 * 1024;
constexpr int64_t kKeepBytes = 4 * 1024 * 1024;
constexpr int64_t kKeepShare = 16;
constexpr int64_t kKeepArticles = 8;
constexpr int64_t kSideQueueDistance = 256 * 1024 * 1024;
constexpr int kSideMaxActive = 12;
constexpr int kSidePoolLimit = 128;
constexpr int kSidePipeline = 2;
constexpr int kSideMaxWorkers = 48;
constexpr int kWorkerMargin = 8;
// Extra threads that only exist so a demand article or a hedge can grab a
// free connection while every prefetch worker is stuck on a slow batch.
constexpr int kUrgentWorkers = 2;
constexpr double kHedgeSeconds = 4.0;
constexpr double kHedgeMaxSeconds = 12.0;
constexpr double kHedgeFactor = 2.5;
constexpr double kHedgePinnedSeconds = 1.2;
constexpr double kHedgePinnedMaxSeconds = 3.0;
constexpr double kHedgePinnedFactor = 2.5;
constexpr int kHedgeMaxActive = 3;
constexpr int kHedgeMaxSpeculative = 1;
constexpr int64_t kHedgeWindowMin = 2 * 1024 * 1024;
constexpr int64_t kHedgeWindowMax = 8 * 1024 * 1024;
constexpr double kHedgeAcquireSeconds = 2.0;
// Warm, authenticated connections kept aside for the articles the player
// really waits for, so a seek never waits for a TLS handshake.
constexpr int kStandbyMax = 8;
constexpr int kUrgentReserveMax = 2;
constexpr double kSeekBoostSeconds = 2.5;
// Right after a seek the box's whole Usenet throughput is shared by every
// fetch that runs at once, so a herd of workers makes the article the player
// waits for arrive late. Keep only a few fetches in flight for a moment.
constexpr double kSeekBurstSeconds = 1.2;
constexpr int kBurstMax = 5;
constexpr double kSeekPinnedSeconds = 0.6;
constexpr double kSeekPrefetchSeconds = 3.0;
constexpr int64_t kMaxArticleBytes = 16 * 1024 * 1024;
constexpr int64_t kCancelLimitMax = 16 * 1024 * 1024;
constexpr int64_t kBoundaryKeepBytes = 4 * 1024 * 1024;
constexpr int64_t kCuesParseBytes = 4096;
constexpr int64_t kTailCacheMaxBytes = 8 * 1024 * 1024;
// Head articles kept until close so the next open can start from the plan
// cache instead of fetching the MKV header and stream info again.
constexpr int kHeadCacheArticles = 12;

using ChunkPtr = std::shared_ptr<const std::vector<uint8_t>>;

struct Article
{
  std::vector<uint8_t> data;
  size_t ready = 0;
  size_t written = 0;
  size_t expected = 0;
  int64_t yenc_begin = 0;
  int64_t file_size = 0;
  bool meta_known = false;
  bool done = false;
  bool failed = false;
  bool superseded = false;
  bool zero_filled = false;
  bool counted = false;
  std::string error;
};

struct Job
{
  uint64_t key = 0;
  int part = 0;
  int article = 0;
  int avoid = -1;
  bool hedge = false;
  bool side = false;
  bool urgent = false;
  bool warm = false;
  bool burst = false;
};

struct QueueEntry
{
  int64_t distance = 0;
  uint64_t key = 0;
};

struct QueueOrder
{
  bool operator()(const QueueEntry& left, const QueueEntry& right) const
  {
    if (left.distance != right.distance)
      return left.distance < right.distance;
    return left.key < right.key;
  }
};

uint64_t MakeKey(int part, int article)
{
  return (static_cast<uint64_t>(static_cast<uint32_t>(part)) << 32) |
         static_cast<uint32_t>(article);
}

int PartOf(uint64_t key)
{
  return static_cast<int>(key >> 32);
}

int ArticleOf(uint64_t key)
{
  return static_cast<int>(key & 0xFFFFFFFFu);
}

double Now()
{
  const auto stamp = std::chrono::steady_clock::now().time_since_epoch();
  return std::chrono::duration<double>(stamp).count();
}

// Returns 1 when a full EBML element header was read, 0 when more bytes are
// needed, -1 when the bytes are not EBML.
int ReadElementHeader(const uint8_t* data, size_t size, size_t& pos, uint32_t& id,
                      uint64_t& len, bool& unknown)
{
  if (pos >= size)
    return 0;
  const uint8_t first = data[pos];
  if (first == 0)
    return -1;
  size_t id_len = 1;
  uint8_t mask = 0x80;
  while (id_len <= 4 && (first & mask) == 0)
  {
    mask >>= 1;
    ++id_len;
  }
  if (id_len > 4)
    return -1;
  if (pos + id_len > size)
    return 0;
  uint32_t value = 0;
  for (size_t i = 0; i < id_len; ++i)
    value = (value << 8) | data[pos + i];

  const size_t size_pos = pos + id_len;
  if (size_pos >= size)
    return 0;
  const uint8_t sfirst = data[size_pos];
  if (sfirst == 0)
    return -1;
  size_t len_len = 1;
  mask = 0x80;
  while (len_len <= 8 && (sfirst & mask) == 0)
  {
    mask >>= 1;
    ++len_len;
  }
  if (len_len > 8)
    return -1;
  if (size_pos + len_len > size)
    return 0;
  uint64_t length = static_cast<uint64_t>(sfirst & (mask - 1));
  for (size_t i = 1; i < len_len; ++i)
    length = (length << 8) | data[size_pos + i];
  const uint64_t all_ones =
      len_len >= 8 ? 0x00FFFFFFFFFFFFFFULL : ((1ULL << (7 * len_len)) - 1);
  unknown = (length == all_ones);
  id = value;
  len = length;
  pos = size_pos + len_len;
  return 1;
}

// Matroska SeekHead -> Cues pointer, or a Cues element right in the head.
// 1 = found, 0 = need more bytes, -1 = not usable.
int FindMkvCuesOffset(const uint8_t* data, size_t size, int64_t& cues_offset)
{
  size_t pos = 0;
  uint32_t id = 0;
  uint64_t len = 0;
  bool unknown = false;
  int step = ReadElementHeader(data, size, pos, id, len, unknown);
  if (step <= 0)
    return step;
  if (id != 0x1A45DFA3 || unknown)
    return -1;
  if (len > size - pos)
    return 0;
  pos += static_cast<size_t>(len);

  step = ReadElementHeader(data, size, pos, id, len, unknown);
  if (step <= 0)
    return step;
  if (id != 0x18538067)
    return -1;
  const int64_t segment_start = static_cast<int64_t>(pos);
  for (;;)
  {
    const size_t element_start = pos;
    step = ReadElementHeader(data, size, pos, id, len, unknown);
    if (step <= 0)
      return step;
    if (id == 0x1C53BB6B)
    {
      cues_offset = static_cast<int64_t>(element_start);
      return 1;
    }
    if (id == 0x114D9B74)
    {
      if (unknown)
        return -1;
      if (len > size - pos)
        return 0;
      const size_t seek_end = pos + static_cast<size_t>(len);
      size_t inner = pos;
      while (inner < seek_end)
      {
        uint32_t child_id = 0;
        uint64_t child_len = 0;
        bool child_unknown = false;
        int child_step =
            ReadElementHeader(data, seek_end, inner, child_id, child_len, child_unknown);
        if (child_step <= 0)
          break;
        if (child_unknown || child_len > seek_end - inner)
          break;
        const size_t child_end = inner + static_cast<size_t>(child_len);
        if (child_id == 0x4DBB)
        {
          uint32_t seek_id = 0;
          bool have_id = false;
          uint64_t seek_offset = 0;
          bool have_offset = false;
          size_t p = inner;
          while (p < child_end)
          {
            uint32_t sub_id = 0;
            uint64_t sub_len = 0;
            bool sub_unknown = false;
            int sub_step = ReadElementHeader(data, child_end, p, sub_id, sub_len, sub_unknown);
            if (sub_step <= 0)
              break;
            if (sub_unknown || sub_len > child_end - p)
              break;
            if (sub_id == 0x53AB && sub_len >= 1 && sub_len <= 4)
            {
              uint32_t value = 0;
              for (size_t i = 0; i < static_cast<size_t>(sub_len); ++i)
                value = (value << 8) | data[p + i];
              seek_id = value;
              have_id = true;
            }
            else if (sub_id == 0x53AC && sub_len >= 1 && sub_len <= 8)
            {
              uint64_t value = 0;
              for (size_t i = 0; i < static_cast<size_t>(sub_len); ++i)
                value = (value << 8) | data[p + i];
              seek_offset = value;
              have_offset = true;
            }
            p += static_cast<size_t>(sub_len);
          }
          if (have_id && have_offset && seek_id == 0x1C53BB6B)
          {
            cues_offset = segment_start + static_cast<int64_t>(seek_offset);
            return 1;
          }
        }
        inner = child_end;
      }
      pos = seek_end;
      continue;
    }
    if (id == 0x1F43B675)
      return -1;
    if (unknown)
      return -1;
    if (len > size - pos)
      return 0;
    pos += static_cast<size_t>(len);
  }
}

class Pool
{
public:
  Pool(const ServerConfig& config, int index)
    : config(config), index_(index), limit_(std::max(1, config.connections))
  {
  }

  ~Pool() { Shutdown(); }

  bool Dead() const { return dead_.load(); }
  int Limit() const { return limit_; }

  // Connections currently busy on a batch. Used to spread the fetches over
  // every primary provider instead of filling the first pool to its limit.
  int ActiveCount()
  {
    std::lock_guard<std::mutex> lock(mutex_);
    return static_cast<int>(active_.size());
  }

  void SetReserve(int reserve)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    reserve_ = std::max(0, std::min(reserve, limit_ - 1));
    TrimStandbyLocked();
  }

  bool TryAcquire(std::shared_ptr<NntpConnection>& connection, bool& reserved,
                  bool may_reserve, bool& at_reserve_limit, bool& standby,
                  bool protect_last = false)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    standby = false;
    if (dead_.load())
      return false;
    const auto now = std::chrono::steady_clock::now();
    if (may_reserve)
    {
      while (!standby_.empty() && (!protect_last || standby_.size() > 1))
      {
        Pooled item = std::move(standby_.back());
        standby_.pop_back();
        if (StaleLocked(item, now))
          continue;
        connection = std::move(item.connection);
        active_.push_back(connection);
        reserved = false;
        standby = true;
        return true;
      }
    }
    while (!idle_.empty())
    {
      Pooled item = std::move(idle_.back());
      idle_.pop_back();
      if (StaleLocked(item, now))
        continue;
      connection = std::move(item.connection);
      active_.push_back(connection);
      reserved = false;
      return true;
    }
    const int usable = may_reserve ? limit_ : limit_ - reserve_;
    if (count_ < usable)
    {
      ++count_;
      connection.reset();
      reserved = true;
      return true;
    }
    if (!may_reserve && count_ >= usable && count_ < limit_)
      at_reserve_limit = true;
    return false;
  }

  bool Connected(std::shared_ptr<NntpConnection> connection)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    if (dead_.load())
    {
      count_ = std::max(0, count_ - 1);
      return false;
    }
    active_.push_back(std::move(connection));
    return true;
  }

  void ConnectFailed()
  {
    std::lock_guard<std::mutex> lock(mutex_);
    count_ = std::max(0, count_ - 1);
  }

  void MarkDead()
  {
    std::lock_guard<std::mutex> lock(mutex_);
    dead_.store(true);
  }

  // Reserves one connection slot so the prewarm thread can open a connection
  // that sits in standby_ and is ready for the next seek. Returns false when
  // the reserve is already full or the pool has no free slot.
  bool ReserveWarmSlot()
  {
    std::lock_guard<std::mutex> lock(mutex_);
    if (dead_.load() || reserve_ <= 0)
      return false;
    if (static_cast<int>(standby_.size()) >= reserve_)
      return false;
    if (count_ >= limit_)
      return false;
    ++count_;
    return true;
  }

  void AddStandby(const std::shared_ptr<NntpConnection>& connection)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    if (dead_.load())
    {
      count_ = std::max(0, count_ - 1);
      return;
    }
    Pooled item{connection, std::chrono::steady_clock::now()};
    if (static_cast<int>(standby_.size()) < reserve_)
    {
      standby_.push_back(std::move(item));
      return;
    }
    idle_.push_back(std::move(item));
  }

  void Narrow()
  {
    std::lock_guard<std::mutex> lock(mutex_);
    if (limit_ > 1)
      --limit_;
    reserve_ = std::max(0, std::min(reserve_, limit_ - 1));
    TrimStandbyLocked();
  }

  void Release(const std::shared_ptr<NntpConnection>& connection, bool warm = false)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    EraseActive(connection.get());
    if (dead_.load())
    {
      count_ = std::max(0, count_ - 1);
      return;
    }
    Pooled item{connection, std::chrono::steady_clock::now()};
    if (warm && static_cast<int>(standby_.size()) < reserve_)
    {
      standby_.push_back(std::move(item));
      return;
    }
    idle_.push_back(std::move(item));
  }

  void Discard(const std::shared_ptr<NntpConnection>& connection)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    EraseActive(connection.get());
    count_ = std::max(0, count_ - 1);
  }

  void FlushIdle()
  {
    std::vector<Pooled> idle;
    {
      std::lock_guard<std::mutex> lock(mutex_);
      idle.swap(idle_);
      count_ = std::max(0, count_ - static_cast<int>(idle.size()));
    }
    for (auto& item : idle)
      item.connection->Abort();
    if (!idle.empty())
      Trace("pool %d flushed %zu idle connection(s)", index_, idle.size());
  }

  void Shutdown()
  {
    std::vector<Pooled> idle;
    std::vector<Pooled> standby;
    std::vector<std::shared_ptr<NntpConnection>> active;
    {
      std::lock_guard<std::mutex> lock(mutex_);
      dead_.store(true);
      idle.swap(idle_);
      active.swap(active_);
      standby.swap(standby_);
      count_ = 0;
    }
    Trace("pool %d shutdown, %zu idle, %zu active, %zu standby", index_, idle.size(),
          active.size(), standby.size());
    for (auto& item : idle)
      item.connection->Abort();
    for (auto& connection : active)
      connection->Abort();
    for (auto& item : standby)
      item.connection->Abort();
    Trace("pool %d shutdown done", index_);
  }

  const ServerConfig config;
  const int index_;

private:
  // A pooled connection and the moment it last carried traffic (or was opened).
  // NNTP servers drop sockets left idle for long; reusing one of those costs a
  // failed fetch plus the 200 ms pause before the reconnect, so stale entries
  // are dropped here and the caller opens a fresh connection instead.
  struct Pooled
  {
    std::shared_ptr<NntpConnection> connection;
    std::chrono::steady_clock::time_point since;
  };

  static constexpr int kMaxPooledAgeSeconds = 40;

  bool StaleLocked(const Pooled& item, std::chrono::steady_clock::time_point now)
  {
    if (!item.connection)
      return true;
    if (now - item.since <= std::chrono::seconds(kMaxPooledAgeSeconds))
      return false;
    count_ = std::max(0, count_ - 1);
    item.connection->Abort();
    return true;
  }

  void EraseActive(NntpConnection* connection)
  {
    active_.erase(std::remove_if(active_.begin(), active_.end(),
                                 [connection](const std::shared_ptr<NntpConnection>& item)
                                 { return item.get() == connection; }),
                  active_.end());
  }

  void TrimStandbyLocked()
  {
    while (static_cast<int>(standby_.size()) > reserve_)
    {
      idle_.push_back(std::move(standby_.back()));
      standby_.pop_back();
    }
  }

  std::mutex mutex_;
  std::vector<Pooled> idle_;
  std::vector<std::shared_ptr<NntpConnection>> active_;
  std::vector<Pooled> standby_;
  int count_ = 0;
  int limit_;
  int reserve_ = 0;
  std::atomic<bool> dead_{false};
};

struct Slot
{
  enum class State
  {
    Empty,
    Queued,
    Fetching,
    Ready
  };

  State state = State::Empty;
  std::shared_ptr<Article> article;
  bool zero_filled = false;
  bool counted = false;
  bool side_only = false;
  int64_t bytes = 0;
  int attempts = 0;
  int avoid_pool = -1;
  int fetch_pool = -1;
  double fetch_started = 0;
  bool hedged = false;
  bool urgent = false;
  bool warm = false;
  std::vector<int> missing_pools;
  int64_t queue_distance = 0;
  std::list<uint64_t>::iterator lru;
  bool in_lru = false;
};

struct ActiveBatch
{
  std::vector<uint64_t> keys;
  std::shared_ptr<NntpConnection> connection;
  std::atomic<bool> cancelled{false};
  bool hedge = false;
};
}  // namespace

class Stream::Impl : public std::enable_shared_from_this<Stream::Impl>
{
public:
  explicit Impl(std::shared_ptr<const Plan> plan)
    : plan_(std::move(plan)), part_sizes_(plan_->parts.size()),
      head_logged_(plan_->parts.size(), 0)
  {
    for (size_t index = 0; index < plan_->parts.size(); ++index)
      part_sizes_[index].store(plan_->parts[index].part_size);
    cache_limit_ = plan_->cache;
  }

  ~Impl() { Close(); }

  int64_t Length() const { return plan_->length; }

  bool Usable() const
  {
    std::lock_guard<std::mutex> lock(mutex_);
    return started_ && !closing_.load() && !fatal_.load();
  }

  void ApplyHints(const std::vector<int64_t>& part_sizes, int64_t cues_offset)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    if (started_)
      return;
    for (size_t index = 0; index < part_sizes.size() && index < part_sizes_.size(); ++index)
    {
      const int64_t value = part_sizes[index];
      if (value > 0 && value <= kMaxArticleBytes && part_sizes_[index].load() <= 0)
        part_sizes_[index].store(value);
    }
    if (cues_offset > 0 && cues_offset < plan_->length)
      cues_offset_ = cues_offset;
  }

  bool Start(std::string& error)
  {
    if (started_)
      return true;
    started_ = true;
    started_at_ = Now();

    for (int index = 0; index < static_cast<int>(plan_->servers.size()); ++index)
      pools_.push_back(std::make_unique<Pool>(plan_->servers[index], index));
    // Dedicated side-read pools: same providers and credentials, their own
    // connection allowance (opened lazily, only when side reads run).
    for (int index = 0; index < static_cast<int>(plan_->servers.size()); ++index)
    {
      if (plan_->servers[index].backup)
        continue;
      ServerConfig side = plan_->servers[index];
      side.connections = kSidePoolLimit;
      side_pools_.push_back(
          std::make_unique<Pool>(side, static_cast<int>(pools_.size()) + index));
    }
    if (side_pools_.empty())
    {
      for (int index = 0; index < static_cast<int>(plan_->servers.size()); ++index)
      {
        ServerConfig side = plan_->servers[index];
        side.connections = kSidePoolLimit;
        side_pools_.push_back(
            std::make_unique<Pool>(side, static_cast<int>(pools_.size()) + index));
      }
    }
    int connections = 0;
    int primary_pools = 0;
    for (const auto& pool : pools_)
    {
      connections += pool->Limit();
      if (!pool->config.backup)
        ++primary_pools;
    }
    workers_ = std::max(1, std::min(plan_->workers, std::max(1, connections)));
    urgent_workers_ = connections > 1 ? std::min(kUrgentWorkers, connections - 1) : 0;
    pipeline_ = plan_->pipeline;
    max_attempts_ = std::max(4, static_cast<int>(pools_.size()) * 2 + 1);
    // Standby connections stay warm for the next seek. Keep enough normal
    // slots for every worker so playback throughput does not drop.
    const int share = std::max(1, primary_pools);
    const int worker_share = (workers_ + urgent_workers_ + share - 1) / share;
    int reserve_left = kUrgentReserveMax;
    for (const auto& pool : pools_)
    {
      if (pool->config.backup)
      {
        if (reserve_left > 0 && pool->Limit() >= 4)
        {
          pool->SetReserve(1);
          --reserve_left;
        }
      }
      else if (pool->Limit() >= 8)
      {
        const int reserve =
            std::max(1, std::min({kStandbyMax, pool->Limit() / 2, pool->Limit() - worker_share}));
        pool->SetReserve(reserve);
      }
      else if (pool->Limit() >= 4)
        pool->SetReserve(1);
    }
    Trace("stream start: %d worker(s) + %d urgent x %d, %zu pool(s)", workers_,
          urgent_workers_, pipeline_, pools_.size());

    std::string pList;
    for (const auto& pool : pools_)
    {
      if (!pList.empty())
        pList += ", ";
      pList += pool->config.label + " " + std::to_string(pool->Limit()) +
               (pool->config.backup ? " backup" : "");
    }

    const auto self = shared_from_this();
    try
    {
      const int total_workers = workers_ + urgent_workers_;
      for (int index = 0; index < total_workers; ++index)
      {
        ++active_workers_;
        threads_.emplace_back([self]() { self->WorkerLoop(); });
      }
      threads_.emplace_back([self]() { self->HedgeLoop(); });
      ++active_workers_;
      threads_.emplace_back([self]() { self->PrewarmLoop(); });
    }
    catch (const std::exception& exception)
    {
      error = std::string("cannot start the Usenet workers: ") + exception.what();
      SetFatal(error);
      return false;
    }

    if (part_sizes_[0].load() <= 0 && !EnsurePartSize(0))
    {
      error = "the first article of this release is gone from the provider";
      SetFatal(error);
      return false;
    }

    const int64_t part_size = std::max<int64_t>(1, part_sizes_[0].load());
    const int total_workers = workers_ + urgent_workers_;
    const int64_t in_flight = static_cast<int64_t>(total_workers) * pipeline_;
    const int64_t window_bytes =
        std::min<int64_t>(kHardPrefetchBytes, part_size * (in_flight + kWorkerMargin));
    cache_limit_ = std::max<int64_t>(plan_->cache, window_bytes + part_size);
    const int64_t cache_articles = std::max<int64_t>(2, cache_limit_ / part_size - 1);
    if (static_cast<int64_t>(total_workers) * pipeline_ > cache_articles)
      pipeline_ = std::max(1, static_cast<int>(cache_articles / total_workers));

    char cache_note[96] = {};
    if (cache_limit_ > plan_->cache)
      std::snprintf(cache_note, sizeof(cache_note), " -> %.0f MB (%.2f MB articles)",
                    cache_limit_ / 1048576.0, part_size / 1048576.0);
    Log(LogLevel::Info,
        "stream: %d worker(s) x %d on %d provider(s) [%s], prefetch %.0f MB, cache %.0f MB%s, "
        "timeout %ds",
        workers_, pipeline_, static_cast<int>(pools_.size()), pList.c_str(),
        plan_->prefetch / 1048576.0, plan_->cache / 1048576.0, cache_note, plan_->timeout);

    {
      std::lock_guard<std::mutex> lock(mutex_);
      int64_t local = 0;
      const int head_part = Locate(0, local);
      if (head_part >= 0)
      {
        const int64_t head_size = part_sizes_[head_part].load();
        if (head_size > 0)
        {
          const PlanPart& part = plan_->parts[head_part];
          const int64_t volume_position = part.skip + (0 - part.media_start);
          const int64_t index = volume_position / head_size;
          if (index >= 0 && index < static_cast<int64_t>(part.articles.size()))
          {
            head_key_ = MakeKey(head_part, static_cast<int>(index));
            head_inside_ = volume_position - index * head_size;
          }
        }
      }
      if (cues_offset_ >= 0)
        ScheduleCuesLocked(cues_offset_);
    }

    PinHead();
    WarmTail();
    {
      std::lock_guard<std::mutex> lock(mutex_);
      MaybeDiscoverCuesLocked();
      // Kept articles (head, tail, cues), the one being read and the hedges
      // that may be launched for it all share the cache with the read-ahead
      // window. The window must leave room for them, or every fetched article
      // evicts an unread one and the next read fetches it again.
      keep_reserve_ = static_cast<int64_t>(keep_.size()) + 1 + kHedgeMaxActive + 1;
      Log(LogLevel::Info, "cache keeps %d head and %d tail article(s)", head_keep_,
          tail_keep_);
    }
    ScheduleAhead(0, 0, Lookahead(0, plan_->extent));
    return true;
  }

  void Close()
  {
    std::call_once(close_once_, [this]() { DoClose(); });
  }

  void PrimeFirstArticle(std::vector<uint8_t> data)
  {
    PrimeArticle(0, std::move(data));
  }

  void PrimeArticle(int index, std::vector<uint8_t> data)
  {
    PrimeArticleAt(0, index, std::move(data));
  }

  void PrimeArticleAt(int part_index, int index, std::vector<uint8_t> data)
  {
    if (part_index < 0 || index < 0 || data.empty() ||
        static_cast<size_t>(part_index) >= plan_->parts.size() ||
        static_cast<size_t>(index) >= plan_->parts[part_index].articles.size())
      return;
    const uint64_t key = MakeKey(part_index, index);
    auto article = std::make_shared<Article>();
    article->data = std::move(data);
    article->expected = article->data.size();
    article->written = article->data.size();
    article->ready = article->data.size();
    article->meta_known = true;
    article->done = true;
    article->counted = true;
    const int64_t bytes = static_cast<int64_t>(article->data.size());
    std::lock_guard<std::mutex> lock(mutex_);
    const auto found = slots_.find(key);
    if (found != slots_.end() && found->second.state == Slot::State::Ready)
      return;
    if (!stored_keys_.insert(key).second)
      ++refetches_;
    Slot& slot = slots_[key];
    slot.state = Slot::State::Ready;
    slot.article = article;
    slot.zero_filled = false;
    slot.bytes = bytes;
    slot.counted = true;
    if (part_index == 0 && index == 0)
      part_sizes_[0].store(bytes);
    lru_.push_front(key);
    slot.lru = lru_.begin();
    slot.in_lru = true;
    cache_bytes_ += bytes;
    bytes_decoded_ += bytes;
    cv_.notify_all();
  }

  int64_t Read(int64_t offset, uint8_t* dest, size_t size, bool lead = true)
  {
    if (!started_ || closing_.load() || fatal_.load())
      return -1;
    if (offset < 0 || offset >= plan_->length)
      return 0;
    if (!lead)
      return SideRead(offset, dest, size);
    if (plan_->crypto)
      return CryptoRead(offset, dest, size);

    const bool tail_read =
        plan_->length > 2 * kIndexTailBytes && offset >= plan_->length - kIndexTailBytes;
    const int64_t previous = last_read_.load();
    // Kodi probes the tail once right after opening (to find the MKV index):
    // that probe must not cancel the head prefetch. A later jump to the tail
    // is a real seek and cancels far batches like any other.
    const bool tail_probe = tail_read && previous >= 0 && previous < kIndexTailBytes &&
                            !tail_probe_done_.load();
    bool seek = false;
    if (!tail_probe && previous >= 0 && std::llabs(offset - previous) > kSeekLogBytes)
      seek = true;
    if (!tail_probe)
    {
      if (tail_read)
        tail_probe_done_.store(true);
      last_read_.store(offset);
    }
    if (seek)
    {
      Log(LogLevel::Info, "read jump to %.2f GB (%.0f MB from the previous read)",
          offset / 1073741824.0, (offset - previous) / 1048576.0);
      OnSeek(offset);
      seek_started_ = Now();
      seek_pending_.store(true);
    }
    read_offset_.store(offset);
    if (!tail_probe)
      NotifyPosition(offset, seek);
    const int64_t got = ReadRange(offset, dest, size, false, tail_read);
    if (got > 0)
      read_bytes_.fetch_add(got);
    return got;
  }

  int64_t SideRead(int64_t offset, uint8_t* dest, size_t size)
  {
    const int64_t got = plan_->crypto ? CryptoReadRange(offset, dest, size, true)
                                      : ReadRange(offset, dest, size, true);
    if (got > 0)
    {
      side_bytes_.fetch_add(got);
      side_reads_.fetch_add(1);
    }
    return got;
  }

  // AES-CBC decrypt whole 16-byte blocks; the caller keeps the alignment.
  void DecryptCbc(const uint8_t* in, size_t length, uint8_t* out) const
  {
    mbedtls_aes_context aes;
    mbedtls_aes_init(&aes);
    unsigned char iv[16];
    std::memcpy(iv, plan_->crypto_iv.data(), 16);
    const int bits = static_cast<int>(plan_->crypto_key.size() * 8);
    if (mbedtls_aes_setkey_dec(&aes, plan_->crypto_key.data(), bits) == 0)
      mbedtls_aes_crypt_cbc(&aes, MBEDTLS_AES_DECRYPT, length, iv, in, out);
    else
      std::memset(out, 0, length);
    mbedtls_aes_free(&aes);
  }

  int64_t PlainOf(int64_t storage) const
  {
    return plan_->crypto ? storage - plan_->crypto_shift : storage;
  }

  // Plaintext read of an encrypted archive: plaintext byte p is stored at
  // crypto_shift + p, AES-CBC with the previous cipher block as IV (iv0 for
  // the first block). Reads one block before the wanted range so unaligned
  // Kodi reads decrypt correctly.
  int64_t CryptoRead(int64_t offset, uint8_t* dest, size_t size)
  {
    const int64_t limit = plan_->length;
    const size_t want = static_cast<size_t>(
        std::min<int64_t>(static_cast<int64_t>(size), limit - offset));
    if (want == 0)
      return 0;
    const bool tail_read =
        limit > 2 * kIndexTailBytes && offset >= limit - kIndexTailBytes;
    const int64_t previous = last_read_.load();
    const bool tail_probe = tail_read && previous >= 0 && previous < kIndexTailBytes &&
                            !tail_probe_done_.load();
    bool seek = false;
    if (!tail_probe && previous >= 0 && std::llabs(offset - previous) > kSeekLogBytes)
      seek = true;
    if (!tail_probe)
    {
      if (tail_read)
        tail_probe_done_.store(true);
      last_read_.store(offset);
    }
    const int64_t storage = plan_->crypto_shift + offset;
    if (seek)
    {
      Log(LogLevel::Info, "read jump to %.2f GB (%.0f MB from the previous read)",
          offset / 1073741824.0, (offset - previous) / 1048576.0);
      OnSeek(storage);
      seek_started_ = Now();
      seek_pending_.store(true);
    }
    read_offset_.store(storage);
    if (!tail_probe)
      NotifyPosition(offset, seek);
    const int64_t got = CryptoReadRange(offset, dest, want, false, tail_read);
    if (got > 0)
      read_bytes_.fetch_add(got);
    return got;
  }

  int64_t CryptoReadRange(int64_t offset, uint8_t* dest, size_t size, bool side,
                          bool index_tail = false)
  {
    if (size == 0)
      return 0;
    const int64_t limit = plan_->length;
    if (offset < 0 || offset >= limit)
      return 0;
    const size_t take = static_cast<size_t>(
        std::min<int64_t>(static_cast<int64_t>(size), limit - offset));
    if (take == 0)
      return 0;
    const int64_t position = plan_->crypto_shift + offset;
    const int64_t block = position / 16;
    const int64_t lead = position % 16;
    const size_t need = static_cast<size_t>(lead) + take;
    const size_t padded = (need + 15) / 16 * 16;
    const int64_t storage_start = block > 0 ? 16 * (block - 1) : 0;
    size_t storage_size = padded + (block > 0 ? 16 : 0);
    if (storage_start < 0 || storage_start >= plan_->extent)
      return 0;
    if (storage_start + static_cast<int64_t>(storage_size) > plan_->extent)
    {
      const int64_t room = plan_->extent - storage_start;
      storage_size = static_cast<size_t>(room - room % 16);
    }
    if (storage_size < 16)
      return 0;
    std::vector<uint8_t> cipher(storage_size);
    size_t filled = 0;
    while (filled < storage_size)
    {
      // ReadRange can return a partial article while it is still streaming:
      // keep reading so the CBC window is always complete.
      const int64_t got = ReadRange(storage_start + static_cast<int64_t>(filled),
                                    cipher.data() + filled, storage_size - filled, side,
                                    index_tail);
      if (got <= 0)
        break;
      filled += static_cast<size_t>(got);
    }
    if (filled < 16)
      return 0;
    const size_t usable = filled - filled % 16;
    std::vector<uint8_t> plain(usable);
    DecryptCbc(cipher.data(), usable, plain.data());
    const size_t skip = static_cast<size_t>(block > 0 ? 16 + lead : lead);
    if (skip >= plain.size())
      return 0;
    const size_t avail = std::min(take, plain.size() - skip);
    std::memcpy(dest, plain.data() + skip, avail);
    return static_cast<int64_t>(avail);
  }

  StreamStats Stats() const
  {
    std::lock_guard<std::mutex> lock(mutex_);
    StreamStats stats;
    stats.articles = articles_attempted_.load();
    stats.missing = missing_;
    stats.bytes = bytes_decoded_;
    stats.side_bytes = side_bytes_.load();
    stats.side_reads = side_reads_.load();
    stats.side_articles = side_articles_;
    stats.side_decoded_bytes = side_decoded_bytes_;
    stats.article_seconds = article_seconds_;
    stats.providers = provider_stats_;
    stats.cancellations = cancellations_;
    stats.hedges = hedges_started_;
    stats.part_sizes.resize(part_sizes_.size());
    for (size_t index = 0; index < part_sizes_.size(); ++index)
      stats.part_sizes[index] = part_sizes_[index].load();
    stats.cues_offset = cues_offset_;
    if (!plan_->parts.empty() && head_keep_ > 0)
    {
      int64_t sum = 0;
      std::vector<CachedArticle> collected;
      for (int index = 0; index < head_keep_; ++index)
      {
        const auto found = slots_.find(MakeKey(0, index));
        if (found == slots_.end())
          break;
        const Slot& slot = found->second;
        if (slot.state != Slot::State::Ready || slot.zero_filled || !slot.article ||
            slot.article->failed || !slot.article->done || slot.article->data.empty() ||
            slot.article->data.size() != static_cast<size_t>(slot.article->expected))
          break;
        sum += static_cast<int64_t>(slot.article->data.size());
        if (sum > 16 * 1024 * 1024)
          break;
        CachedArticle entry;
        entry.part = 0;
        entry.index = index;
        entry.data = slot.article->data;
        collected.push_back(std::move(entry));
      }
      if (!collected.empty())
        stats.head_articles = std::move(collected);
    }
    if (cues_offset_ > 0 && !plan_->parts.empty())
    {
      int64_t local = 0;
      const int64_t storage = plan_->crypto ? plan_->crypto_shift + cues_offset_ : cues_offset_;
      const int part_index = Locate(storage, local);
      if (part_index >= 0)
      {
        const PlanPart& part = plan_->parts[part_index];
        const int64_t part_size = part_sizes_[part_index].load();
        const int total = static_cast<int>(part.articles.size());
        if (part_size > 0 && total > 0)
        {
          const int64_t volume_position = part.skip + local;
          const int start = static_cast<int>(volume_position / part_size);
          if (start >= 0 && start < total)
          {
            bool complete = true;
            int64_t sum = 0;
            std::vector<CachedArticle> collected;
            for (int index = start; index < total; ++index)
            {
              const auto found = slots_.find(MakeKey(part_index, index));
              if (found == slots_.end())
              {
                complete = false;
                break;
              }
              const Slot& slot = found->second;
              if (slot.state != Slot::State::Ready || slot.zero_filled || !slot.article ||
                  slot.article->failed || !slot.article->done || slot.article->data.empty() ||
                  slot.article->data.size() != static_cast<size_t>(slot.article->expected))
              {
                complete = false;
                break;
              }
              sum += static_cast<int64_t>(slot.article->data.size());
              if (sum > kTailCacheMaxBytes)
              {
                complete = false;
                break;
              }
              CachedArticle entry;
              entry.part = part_index;
              entry.index = index;
              entry.data = slot.article->data;
              collected.push_back(std::move(entry));
            }
            if (complete && !collected.empty())
              stats.tail_articles = std::move(collected);
          }
        }
      }
    }
    return stats;
  }

  void SetStatsSink(StatsSink sink)
  {
    stats_sink_ = std::move(sink);
  }

  void SetPositionSink(PositionSink sink)
  {
    position_sink_ = std::move(sink);
  }

  void SetSideLimit(int limit)
  {
    if (limit <= 0)
      return;
    const int clamped = std::min(limit, kSidePoolLimit);
    side_limit_.store(clamped);
    std::lock_guard<std::mutex> lock(mutex_);
    if (closing_.load() || fatal_.load())
      return;
    const int per_batch = std::max(1, std::max(pipeline_, kSidePipeline));
    const int needed = std::min(kSideMaxWorkers, (clamped + per_batch - 1) / per_batch);
    while (side_workers_ < needed)
    {
      ++side_workers_;
      ++active_workers_;
      threads_.emplace_back([this]() { WorkerLoop(true); });
    }
  }

  void TrimSidePools()
  {
    for (const auto& pool : side_pools_)
      pool->FlushIdle();
  }

  void NotifyPosition(int64_t offset, bool force)
  {
    if (!position_sink_)
      return;
    const double now = Now();
    if (!force && std::llabs(offset - last_pos_sent_) < 2 * 1024 * 1024 &&
        now - last_pos_time_ < 1.0)
      return;
    last_pos_sent_ = offset;
    last_pos_time_ = now;
    position_sink_(offset);
  }

  std::string LastError() const
  {
    std::lock_guard<std::mutex> lock(mutex_);
    return last_error_;
  }

private:
  class Sink : public BodySink
  {
  public:
    Sink(Impl* owner, const Job& job) : owner_(owner), job_(job) {}

    void OnMeta(const YencMeta& meta) override
    {
      accepted_ = owner_->OnAttemptMeta(job_, attempt_, meta, yielded_, meta_error_);
    }

    void OnData(const uint8_t* data, size_t size) override
    {
      if (accepted_)
        owner_->OnAttemptData(job_, attempt_, data, size);
    }

    void OnDone(const NntpBodyResult& result) override
    {
      completed_ = true;
      if (accepted_)
      {
        owner_->CompleteAttempt(job_, attempt_, result, pool_index_);
        return;
      }
      if (yielded_)
      {
        owner_->RequeueJobs({job_}, true, false);
        return;
      }
      if (meta_error_.empty())
      {
        if (result.missing)
          meta_error_ = "article is missing";
        else if (!result.ok)
          meta_error_ = result.error.empty() ? "bad yEnc" : result.error;
      }
      if (meta_error_.empty())
        return;
      owner_->AttemptRejected(job_, meta_error_, result.missing, pool_index_);
    }

    Impl* owner_;
    Job job_;
    std::shared_ptr<Article> attempt_;
    bool accepted_ = false;
    bool yielded_ = false;
    bool completed_ = false;
    std::string meta_error_;
    int pool_index_ = -1;
  };

  double HedgeThresholdLocked(bool pinned) const
  {
    double seconds = 0;
    int64_t articles = 0;
    for (const auto& pool : pools_)
    {
      if (pool->config.backup)
        continue;
      const auto found = provider_stats_.find(pool->config.label);
      if (found == provider_stats_.end() || found->second.articles <= 0)
        continue;
      seconds += found->second.seconds;
      articles += found->second.articles;
    }
    const bool boost = Now() < seek_boost_until_;
    if (pinned)
    {
      if (boost)
        return kSeekPinnedSeconds;
      const double base =
          articles >= 8 ? (seconds / articles) * kHedgePinnedFactor : kHedgePinnedSeconds;
      return std::min(kHedgePinnedMaxSeconds, std::max(kHedgePinnedSeconds, base));
    }
    double threshold = kHedgeSeconds;
    if (articles >= 8)
    {
      const double average = seconds / articles;
      threshold = std::max(kHedgeSeconds, average * kHedgeFactor);
    }
    if (boost)
      threshold = std::min(kSeekPrefetchSeconds, threshold);
    return std::min(kHedgeMaxSeconds, threshold);
  }

  int64_t HedgeWindowBytes() const
  {
    return std::min(kHedgeWindowMax, std::max(kHedgeWindowMin, plan_->prefetch / 16));
  }

  void HedgeLoop()
  {
    Trace("hedge thread start");
    while (!closing_.load())
    {
      std::this_thread::sleep_for(std::chrono::milliseconds(100));
      if (closing_.load() || fatal_.load())
        break;
      if (pools_.size() < 2)
        continue;
      int live = 0;
      for (const auto& pool : pools_)
        if (!pool->Dead())
          ++live;
      if (live < 2)
        continue;
      bool queued = false;
      {
        std::lock_guard<std::mutex> lock(mutex_);
        const double now = Now();
        const double pinned_threshold = HedgeThresholdLocked(true);
        const double prefetch_threshold = HedgeThresholdLocked(false);
        const int64_t read = read_offset_.load();
        const int64_t window_end = read + HedgeWindowBytes();
        int active = 0;
        int active_speculative = 0;
        for (const auto& item : slots_)
        {
          const Slot& slot = item.second;
          if (slot.hedged && slot.state == Slot::State::Fetching)
          {
            ++active;
            if (pinned_.count(item.first) == 0)
              ++active_speculative;
          }
        }
        int budget = kHedgeMaxActive - active;
        int speculative_budget = kHedgeMaxSpeculative - active_speculative;
        if (budget > 0)
        {
          struct Candidate
          {
            uint64_t key = 0;
            int64_t distance = 0;
            bool pinned = false;
          };
          std::vector<Candidate> candidates;
          for (auto& item : slots_)
          {
            Slot& slot = item.second;
            if (slot.state != Slot::State::Fetching || slot.hedged ||
                slot.fetch_started <= 0.0)
              continue;
            // Chapter pictures never borrow a backup connection: only the
            // player's own read-ahead may hedge.
            if (slot.side_only)
              continue;
            const bool pinned = pinned_.count(item.first) != 0;
            const double threshold = pinned ? pinned_threshold : prefetch_threshold;
            if (now - slot.fetch_started < threshold)
              continue;
            const int64_t start = SlotStart(item.first);
            const int64_t part_size = part_sizes_[PartOf(item.first)].load();
            const int64_t size = part_size > 0 ? part_size : slot.bytes;
            const bool near_read = start + size > read && start < window_end;
            if (!pinned && !near_read)
              continue;
            const int64_t distance = start > read ? start - read : read - start;
            candidates.push_back({item.first, distance, pinned});
          }
          std::sort(candidates.begin(), candidates.end(),
                    [](const Candidate& left, const Candidate& right)
                    {
                      if (left.pinned != right.pinned)
                        return left.pinned;
                      return left.distance < right.distance;
                    });
          for (const Candidate& candidate : candidates)
          {
            if (budget <= 0)
              break;
            if (!candidate.pinned && speculative_budget <= 0)
              break;
            const auto found = slots_.find(candidate.key);
            if (found == slots_.end())
              continue;
            Slot& slot = found->second;
            if (slot.state != Slot::State::Fetching || slot.hedged)
              continue;
            slot.hedged = true;
            Job job;
            job.key = candidate.key;
            job.part = PartOf(candidate.key);
            job.article = ArticleOf(candidate.key);
            job.avoid = slot.fetch_pool;
            job.hedge = true;
            job.urgent = candidate.pinned;
            job.side = slot.side_only;
            if (candidate.pinned)
              urgent_.push_back(job);
            else
              hedges_.push_back(job);
            ++hedges_started_;
            --budget;
            if (!candidate.pinned)
              --speculative_budget;
            queued = true;
            if (hedge_logs_ < 20)
            {
              ++hedge_logs_;
              Log(LogLevel::Info, "hedge %d:%d after %.1f s (%s)", job.part, job.article,
                  now - slot.fetch_started,
                  candidate.pinned ? "waiting" : "prefetch");
            }
          }
        }
      }
      if (queued)
        job_cv_.notify_all();
    }
    Trace("hedge thread exit");
  }

  // Keeps a few idle connections logged in and ready, like the prewarmed
  // runtime of the Nuvio sidecar: after a seek every worker can start a
  // fetch at once instead of paying TCP/TLS/AUTH again.
  void PrewarmLoop()
  {
    Trace("prewarm thread start");
    for (;;)
    {
      std::this_thread::sleep_for(std::chrono::milliseconds(50));
      if (closing_.load() || fatal_.load())
        break;
      bool created = false;
      for (const auto& owner : pools_)
      {
        if (closing_.load() || fatal_.load())
          break;
        Pool* pool = owner.get();
        if (pool->Dead() || !pool->ReserveWarmSlot())
          continue;
        const int timeout = plan_->timeout > 0 ? std::min(plan_->timeout, 8) : 8;
        try
        {
          auto connection =
              std::make_shared<NntpConnection>(pool->config, timeout, plan_->cacert);
          pool->AddStandby(connection);
          created = true;
          Trace("prewarm %s: standby ready", pool->config.label.c_str());
        }
        catch (const NntpTooManyError& exception)
        {
          pool->ConnectFailed();
          pool->Narrow();
          LogWarning("provider", pool->config.label + ": " + exception.what());
        }
        catch (const NntpAuthError& exception)
        {
          pool->ConnectFailed();
          pool->MarkDead();
          LogWarning("provider", pool->config.label + ": " + exception.what());
        }
        catch (const std::exception& exception)
        {
          pool->ConnectFailed();
          LogWarning("provider", pool->config.label + ": " + exception.what());
        }
      }
      if (created)
        std::this_thread::sleep_for(std::chrono::milliseconds(150));
    }
    --active_workers_;
    Trace("prewarm thread exit");
  }

  void WorkerLoop(bool side_worker = false)
  {
    const int worker_id = next_worker_id_.fetch_add(1);
    Trace("worker %d start%s", worker_id, side_worker ? " (side)" : "");
    try
    {
      for (;;)
      {
        std::vector<Job> jobs;
        uint64_t epoch = 0;
        {
          std::unique_lock<std::mutex> lock(mutex_);
          job_cv_.wait(lock,
                       [this, side_worker]()
                       {
                         if (closing_.load() || fatal_.load())
                           return true;
                         if (side_worker)
                           return HasQueuedSideLocked();
                         return !urgent_.empty() || !warm_.empty() || !hedges_.empty() ||
                                !queue_.empty();
                       });
          if (closing_.load() || fatal_.load())
            break;
          jobs = side_worker ? TakeSideBatchLocked(&epoch) : TakeBatchLocked(&epoch);
        }
        if (!jobs.empty())
          FetchBatch(jobs, epoch);
        else
          std::this_thread::sleep_for(std::chrono::milliseconds(10));
        if (closing_.load() || fatal_.load())
          break;
      }
    }
    catch (const std::exception& exception)
    {
      Trace("worker %d exception: %s", worker_id, exception.what());
      Log(LogLevel::Error, "worker stopped: %s", exception.what());
    }
    catch (...)
    {
      Trace("worker %d unknown exception", worker_id);
      Log(LogLevel::Error, "worker stopped");
    }
    Trace("worker %d exit", worker_id);
    --active_workers_;
  }

  bool HasQueuedSideLocked() const
  {
    if (SideFetchingLocked() >= SideLimit())
      return false;
    for (auto entry = queue_.lower_bound(QueueEntry{kSideQueueDistance, 0});
         entry != queue_.end(); ++entry)
    {
      const auto found = slots_.find(entry->key);
      if (found != slots_.end() && found->second.side_only &&
          found->second.state == Slot::State::Queued && !found->second.urgent &&
          !found->second.warm)
        return true;
    }
    return false;
  }

  std::vector<Job> TakeSideBatchLocked(uint64_t* epoch)
  {
    *epoch = seek_epoch_;
    std::vector<Job> jobs;
    int side_active = SideFetchingLocked();
    const int side_max = SideLimit();
    const int limit = std::max(pipeline_, kSidePipeline);
    auto entry = queue_.lower_bound(QueueEntry{kSideQueueDistance, 0});
    while (entry != queue_.end() && static_cast<int>(jobs.size()) < limit)
    {
      if (side_active >= side_max)
        break;
      const auto found = slots_.find(entry->key);
      if (found == slots_.end() || found->second.state != Slot::State::Queued)
      {
        entry = queue_.erase(entry);
        continue;
      }
      Slot& slot = found->second;
      if (!slot.side_only || slot.urgent || slot.warm)
      {
        ++entry;
        continue;
      }
      const uint64_t key = entry->key;
      entry = queue_.erase(entry);
      Job job = StartJobLocked(key, slot);
      job.side = true;
      ++side_active;
      jobs.push_back(job);
    }
    return jobs;
  }

  int SideFetchingLocked() const
  {
    int active = 0;
    for (const auto& item : slots_)
      if (item.second.side_only && item.second.state == Slot::State::Fetching)
        ++active;
    return active;
  }

  // Side reads (subtitle extraction, chapter pictures) use their own pools of
  // connections, cloned from the primary providers, so they never take a
  // connection away from the player's stream.
  int SideLimit() const
  {
    int limit = side_limit_.load();
    if (limit <= 0)
      limit = kSideMaxActive;
    return std::min(limit, kSidePoolLimit);
  }

  Job StartJobLocked(uint64_t key, Slot& slot)
  {
    Job job;
    job.key = key;
    job.part = PartOf(key);
    job.article = ArticleOf(key);
    job.avoid = slot.avoid_pool;
    job.side = slot.side_only;
    slot.state = Slot::State::Fetching;
    ++slot.attempts;
    slot.fetch_started = Now();
    slot.fetch_pool = -1;
    slot.hedged = false;
    if (!slot.counted)
    {
      slot.counted = true;
      ++articles_attempted_;
    }
    return job;
  }

  std::vector<Job> TakeBatchLocked(uint64_t* epoch)
  {
    *epoch = seek_epoch_;
    std::vector<Job> jobs;
    // 1. Demand articles and hedges of articles the player waits for.
    while (!urgent_.empty())
    {
      Job queued = urgent_.front();
      urgent_.pop_front();
      const auto found = slots_.find(queued.key);
      if (found == slots_.end())
        continue;
      Slot& slot = found->second;
      if (queued.hedge)
      {
        if (slot.state != Slot::State::Fetching || !slot.hedged)
          continue;
        queued.part = PartOf(queued.key);
        queued.article = ArticleOf(queued.key);
        queued.urgent = true;
        return {queued};
      }
      if (slot.state != Slot::State::Queued || !slot.urgent)
        continue;
      slot.urgent = false;
      slot.warm = false;
      Job job = StartJobLocked(queued.key, slot);
      job.urgent = true;
      Trace("urgent %d:%d start", job.part, job.article);
      return {job};
    }
    // 2. Startup warmers: MKV Cues, tail article, next part head.
    while (!warm_.empty())
    {
      const uint64_t key = warm_.front();
      warm_.pop_front();
      const auto found = slots_.find(key);
      if (found == slots_.end())
        continue;
      Slot& slot = found->second;
      if (slot.state != Slot::State::Queued || !slot.warm)
        continue;
      slot.warm = false;
      slot.urgent = false;
      Job job = StartJobLocked(key, slot);
      job.warm = true;
      job.urgent = true;
      Trace("warm %d:%d start", job.part, job.article);
      return {job};
    }
    // 3. Speculative hedges.
    while (!hedges_.empty())
    {
      Job job = hedges_.front();
      hedges_.pop_front();
      const auto found = slots_.find(job.key);
      if (found == slots_.end() || found->second.state != Slot::State::Fetching ||
          !found->second.hedged)
        continue;
      job.hedge = true;
      return {job};
    }
    // 4. Normal prefetch batches.
    if (queue_.empty())
      return jobs;
    const double now = Now();
    const bool boost = now < seek_boost_until_;
    const bool burst = now < seek_burst_until_;
    if (burst && burst_active_ >= kBurstMax)
      return jobs;
    // During the seek boost spread consecutive articles over connections so
    // the player's next reads arrive in parallel instead of one by one.
    const int batch_limit = boost ? 1 : pipeline_;
    const int side_batch_limit = boost ? 1 : std::max(pipeline_, kSidePipeline);
    int avoid = -2;
    int side_active = SideFetchingLocked();
    const int side_max = SideLimit();
    auto entry = queue_.begin();
    while (entry != queue_.end())
    {
      const int limit_now = jobs.empty() || !jobs.front().side ? batch_limit : side_batch_limit;
      if (static_cast<int>(jobs.size()) >= limit_now)
        break;
      const auto found = slots_.find(entry->key);
      if (found == slots_.end() || found->second.state != Slot::State::Queued)
      {
        entry = queue_.erase(entry);
        continue;
      }
      Slot& slot = found->second;
      if (slot.urgent || slot.warm)
      {
        entry = queue_.erase(entry);
        continue;
      }
      if (avoid == -2)
        avoid = slot.avoid_pool;
      // Side reads (chapter pictures, subtitle extraction) never hold more
      // than SideLimit() connections: the player's stream goes first.
      if (slot.avoid_pool != avoid ||
          (!jobs.empty() && slot.side_only != jobs.front().side) ||
          (slot.side_only && side_active >= side_max))
      {
        ++entry;
        continue;
      }
      // A cold part probe can take seconds; never let it hold back the
      // articles of the part that is being read right now.
      const bool head_probe =
          ArticleOf(entry->key) == 0 && part_sizes_[PartOf(entry->key)].load() <= 0;
      if ((head_probe || entry->key == tail_key_) && !jobs.empty())
        break;
      const uint64_t key = entry->key;
      entry = queue_.erase(entry);
      Job job = StartJobLocked(key, slot);
      job.side = slot.side_only;
      if (burst && !job.side)
      {
        job.burst = true;
        ++burst_active_;
      }
      if (job.side)
        ++side_active;
      jobs.push_back(job);
      if (head_probe || key == tail_key_)
        break;
    }
    return jobs;
  }

  bool Acquire(int avoid, std::shared_ptr<NntpConnection>& connection, Pool*& pool,
               std::string& error, double limit_seconds = 0.0, bool may_reserve = false,
               bool* deferred = nullptr, bool allow_backup = true, bool wait_for_slot = true,
               bool* from_standby = nullptr, bool protect_standby = false, bool side = false)
  {
    const double started = Now();
    bool at_reserve_limit = false;
    for (;;)
    {
      if (closing_.load())
      {
        error = "closing";
        return false;
      }
      if (limit_seconds > 0 && Now() - started >= limit_seconds)
      {
        error = "no free connection for the hedge";
        return false;
      }
      bool any = false;
      bool attempted = false;
      bool skipped_backup = false;
      // Spread fetches over every primary provider: the busiest pool is
      // tried last, the backup providers only after all primaries failed.
      // Side reads use their own pools first, then the normal pools.
      std::vector<Pool*> order;
      order.reserve(pools_.size() + side_pools_.size());
      auto rank_pools = [&order](const std::vector<std::unique_ptr<Pool>>& list)
      {
        std::vector<std::pair<int, int>> ranked;
        ranked.reserve(list.size());
        for (int index = 0; index < static_cast<int>(list.size()); ++index)
        {
          if (list[index]->config.backup)
            continue;
          ranked.emplace_back(list[index]->ActiveCount(), index);
        }
        std::stable_sort(ranked.begin(), ranked.end(),
                         [](const std::pair<int, int>& left, const std::pair<int, int>& right)
                         { return left.first < right.first; });
        for (const auto& item : ranked)
          order.push_back(list[item.second].get());
        for (int index = 0; index < static_cast<int>(list.size()); ++index)
        {
          if (list[index]->config.backup)
            order.push_back(list[index].get());
        }
      };
      if (side && !side_pools_.empty())
        rank_pools(side_pools_);
      rank_pools(pools_);
      for (Pool* candidate : order)
      {
        if (candidate->index_ == avoid || candidate->Dead())
          continue;
        if (candidate->config.backup && !allow_backup)
        {
          skipped_backup = true;
          continue;
        }
        any = true;
        std::shared_ptr<NntpConnection> found;
        bool reserved = false;
        bool reserve_hit = false;
        bool standby = false;
        if (!candidate->TryAcquire(found, reserved, may_reserve, reserve_hit, standby,
                                   protect_standby))
        {
          if (reserve_hit)
            at_reserve_limit = true;
          continue;
        }
        attempted = true;
        if (found)
        {
          connection = std::move(found);
          pool = candidate;
          if (from_standby)
            *from_standby = standby;
          return true;
        }
        try
        {
          auto created =
              std::make_shared<NntpConnection>(candidate->config, plan_->timeout, plan_->cacert);
          if (!candidate->Connected(created))
          {
            error = "the provider is closing";
          }
          else
          {
            connection = std::move(created);
            pool = candidate;
            return true;
          }
        }
        catch (const NntpTooManyError& exception)
        {
          candidate->ConnectFailed();
          candidate->Narrow();
          error = exception.what();
        }
        catch (const NntpAuthError& exception)
        {
          candidate->ConnectFailed();
          candidate->MarkDead();
          error = exception.what();
        }
        catch (const std::exception& exception)
        {
          candidate->ConnectFailed();
          error = exception.what();
          LogWarning("provider", candidate->config.label + ": " + error);
        }
      }
      if (!any)
      {
        if (skipped_backup && !may_reserve)
        {
          if (deferred)
            *deferred = true;
          error = "connections are busy";
          return false;
        }
        if (error.empty())
          error = "no Usenet provider is available";
        return false;
      }
      if (!attempted && at_reserve_limit && !may_reserve)
      {
        if (deferred)
          *deferred = true;
        error = "connections are busy";
        return false;
      }
      if (attempted && !error.empty())
        return false;
      if (!wait_for_slot)
      {
        if (deferred)
          *deferred = true;
        error = "connections are busy";
        return false;
      }
      std::this_thread::sleep_for(std::chrono::milliseconds(5));
    }
  }

  void FetchBatch(const std::vector<Job>& jobs, uint64_t epoch)
  {
    const bool hedge = !jobs.empty() && jobs.front().hedge;
    std::vector<std::string> ids;
    ids.reserve(jobs.size());
    for (const Job& job : jobs)
      ids.push_back(plan_->parts[job.part].articles[job.article]);

    auto batch = std::make_shared<ActiveBatch>();
    batch->hedge = hedge;
    batch->keys.reserve(jobs.size());
    for (const Job& job : jobs)
      batch->keys.push_back(job.key);
    uint64_t batch_id = 0;
    {
      std::lock_guard<std::mutex> lock(mutex_);
      if (closing_.load() || fatal_.load())
        return;
      batch_id = next_batch_id_++;
      active_batches_[batch_id] = batch;
      // The player may have jumped between TakeBatchLocked and this point;
      // check the batch against the new position so a slow old batch can
      // never escape the seek cancellation.
      if (!hedge && epoch != seek_epoch_)
      {
        const int64_t offset = read_offset_.load();
        const int64_t limit = std::min<int64_t>(plan_->prefetch, kCancelLimitMax);
        bool keep = false;
        for (uint64_t key : batch->keys)
        {
          if (SeekKeep(key))
          {
            keep = true;
            break;
          }
          const int64_t start = SlotStart(key);
          const int64_t distance = start > offset ? start - offset : offset - start;
          if (distance <= limit)
          {
            keep = true;
            break;
          }
        }
        if (!keep)
          batch->cancelled.store(true);
      }
    }
    struct BatchGuard
    {
      Impl* owner;
      uint64_t id;
      bool burst;
      ~BatchGuard()
      {
        std::lock_guard<std::mutex> lock(owner->mutex_);
        owner->active_batches_.erase(id);
        if (burst && owner->burst_active_ > 0)
        {
          --owner->burst_active_;
          owner->job_cv_.notify_all();
        }
      }
    } guard{this, batch_id, !hedge && jobs.front().burst};

    std::shared_ptr<NntpConnection> connection;
    Pool* pool = nullptr;
    std::string error;
    bool deferred = false;
    bool may_reserve = false;
    bool demand = false;
    bool boost = false;
    bool primary_alive = false;
    for (const auto& owner : pools_)
      if (!owner->config.backup && !owner->Dead())
        primary_alive = true;
    {
      std::lock_guard<std::mutex> lock(mutex_);
      for (const Job& job : jobs)
      {
        may_reserve = may_reserve || job.urgent;
        if (pinned_.count(job.key) != 0)
          demand = true;
      }
      boost = Now() < seek_boost_until_;
    }
    // Right after a seek the player needs a burst of articles at once: let
    // ordinary prefetch batches borrow the warm standby connections (keeping
    // one per provider for the next urgent demand).
    const bool can_standby = may_reserve || boost;
    const bool protect_standby = boost && !may_reserve;
    // The backup provider only serves hedges, retries that avoid a pool, and
    // the case where every primary provider is gone. Ordinary prefetch waits
    // for a primary connection instead of spending backup quota.
    const bool allow_backup = hedge || jobs.front().avoid >= 0 || !primary_alive;
    const double acquire_started = Now();
    bool from_standby = false;
    if (!Acquire(jobs.front().avoid, connection, pool, error,
                 hedge ? kHedgeAcquireSeconds : 0.0, can_standby, &deferred,
                 allow_backup, hedge || demand || jobs.front().urgent, &from_standby,
                 protect_standby, jobs.front().side))
    {
      if (closing_.load())
        return;
      if (hedge)
      {
        Trace("hedge %d:%d skipped: %s", jobs.front().part, jobs.front().article,
              error.c_str());
        return;
      }
      if (deferred)
      {
        RequeueJobs(jobs, true, false);
        std::this_thread::sleep_for(std::chrono::milliseconds(10));
        return;
      }
      for (const Job& job : jobs)
        HandleFailure(job, -1, false, error);
      return;
    }
    {
      std::lock_guard<std::mutex> lock(mutex_);
      batch->connection = connection;
      if (!hedge && !batch->cancelled)
      {
        for (const Job& job : jobs)
        {
          const auto found = slots_.find(job.key);
          if (found != slots_.end() && found->second.state == Slot::State::Fetching)
            found->second.fetch_pool = pool->index_;
        }
      }
    }
    if (batch->cancelled)
    {
      pool->Discard(connection);
      {
        std::lock_guard<std::mutex> lock(mutex_);
        ++cancellations_;
      }
      Trace("batch cancelled before fetch (%zu article(s))", jobs.size());
      RequeueJobs(jobs, true, true);
      return;
    }
    if (!hedge && (demand || jobs.front().urgent))
      Trace("demand %d:%d fetch on %s (%s, acquire %.2fs)", jobs.front().part,
            jobs.front().article, pool->config.label.c_str(),
            from_standby ? "standby" : "pool", Now() - acquire_started);
    else if (!hedge && from_standby)
    {
      bool log_boost = false;
      {
        std::lock_guard<std::mutex> lock(mutex_);
        if (boost_logs_ < 24)
        {
          ++boost_logs_;
          log_boost = true;
        }
      }
      if (log_boost)
        Trace("boost %d:%d fetch on %s (standby, acquire %.2fs)", jobs.front().part,
              jobs.front().article, pool->config.label.c_str(), Now() - acquire_started);
    }

    std::vector<std::unique_ptr<Sink>> sinks;
    std::vector<BodySink*> sink_ptrs;
    sinks.reserve(jobs.size());
    sink_ptrs.reserve(jobs.size());
    for (const Job& job : jobs)
    {
      auto sink = std::make_unique<Sink>(this, job);
      sink->pool_index_ = pool->index_;
      sink_ptrs.push_back(sink.get());
      sinks.push_back(std::move(sink));
    }

    const double started = Now();
    std::vector<NntpBodyResult> results;
    double first_reply = 0.0;
    try
    {
      results = connection->BodyManyStream(ids, sink_ptrs, &first_reply);
    }
    catch (const NntpTooManyError& exception)
    {
      pool->Discard(connection);
      if (closing_.load())
        return;
      DiscardSinksLocked(sinks);
      if (batch->cancelled)
      {
        RequeueJobs(jobs, true, true);
        return;
      }
      pool->Narrow();
      LogWarning("fetch", exception.what());
      const int avoid = pools_.size() > 1 ? pool->index_ : -1;
      if (!hedge)
      {
        RecordError(pool);
        for (const Job& job : jobs)
          HandleFailure(job, avoid, false, exception.what());
      }
      return;
    }
    catch (const NntpAuthError& exception)
    {
      pool->Discard(connection);
      if (closing_.load())
        return;
      DiscardSinksLocked(sinks);
      if (batch->cancelled)
      {
        RequeueJobs(jobs, true, true);
        return;
      }
      pool->MarkDead();
      LogWarning("fetch", exception.what());
      if (!hedge)
      {
        RecordError(pool);
        for (const Job& job : jobs)
          HandleFailure(job, -1, false, exception.what());
      }
      return;
    }
    catch (const std::exception& exception)
    {
      pool->Discard(connection);
      if (closing_.load())
        return;
      DiscardSinksLocked(sinks);
      if (batch->cancelled)
      {
        Trace("batch cancelled at seek (%zu article(s))", jobs.size());
        {
          std::lock_guard<std::mutex> lock(mutex_);
          ++cancellations_;
        }
        RequeueJobs(jobs, true, true);
        return;
      }
      const std::string reason = exception.what();
      if (!hedge)
      {
        pool->FlushIdle();
        if (reason.find("closed") != std::string::npos)
          std::this_thread::sleep_for(std::chrono::milliseconds(200));
      }
      LogWarning("fetch", pool->config.label + ": " + reason);
      if (!hedge)
      {
        RecordError(pool);
        for (const Job& job : jobs)
          HandleFailure(job, -1, false, reason);
      }
      return;
    }
    const double elapsed = Now() - started;
    {
      std::lock_guard<std::mutex> lock(mutex_);
      active_batches_.erase(batch_id);
      batch->connection.reset();
    }
    if (batch->cancelled)
    {
      pool->Discard(connection);
      {
        std::lock_guard<std::mutex> lock(mutex_);
        ++cancellations_;
      }
      RequeueJobs(jobs, true, true);
      return;
    }
    pool->Release(connection, can_standby);
    RecordBatch(pool, elapsed, results, first_reply);
  }

  void DiscardSinksLocked(std::vector<std::unique_ptr<Sink>>& sinks)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    for (const auto& sink : sinks)
    {
      if (sink->completed_)
        continue;
      const auto& attempt = sink->attempt_;
      if (!attempt)
        continue;
      attempt->failed = true;
      attempt->done = true;
      const auto found = slots_.find(sink->job_.key);
      if (found != slots_.end() && found->second.article == attempt &&
          found->second.state == Slot::State::Fetching)
        found->second.article.reset();
      ReleaseAttemptLocked(attempt);
    }
  }

  bool OnAttemptMeta(const Job& job, std::shared_ptr<Article>& attempt, const YencMeta& meta,
                     bool& yielded, std::string& error)
  {
    const int64_t expected = meta.part_size();
    if (expected <= 0 || expected > kMaxArticleBytes)
    {
      error = "bad yEnc layout";
      return false;
    }
    std::lock_guard<std::mutex> lock(mutex_);
    if (closing_.load() || fatal_.load())
      return false;
    const auto found = slots_.find(job.key);
    if (found == slots_.end())
      return false;
    Slot& slot = found->second;
    if (slot.state == Slot::State::Ready || slot.state != Slot::State::Fetching)
      return false;
    if (job.hedge && !slot.hedged)
      return false;

    attempt = std::make_shared<Article>();
    attempt->expected = static_cast<size_t>(expected);
    attempt->data.resize(attempt->expected);
    attempt->meta_known = true;
    attempt->yenc_begin = meta.part_begin;
    attempt->file_size = meta.file_size;
    attempt->counted = true;
    cache_bytes_ += expected;
    if (!job.hedge)
    {
      if (slot.article && slot.article != attempt)
      {
        slot.article->failed = true;
        slot.article->superseded = true;
        ReleaseAttemptLocked(slot.article);
      }
      slot.article = attempt;
    }
    slot.bytes = expected;

    const int part_index = job.part;
    if (part_sizes_[part_index].load() <= 0)
    {
      const bool last_article =
          static_cast<size_t>(job.article) + 1 >= plan_->parts[part_index].articles.size();
      if (job.article == 0 || !last_article)
      {
        part_sizes_[part_index].store(expected);
        Trace("part %d size learned: %lld bytes", plan_->parts[part_index].id,
              static_cast<long long>(expected));
        OnPartSizeLearnedLocked(part_index);
      }
    }

    const bool demand = pinned_.count(job.key) != 0 || Protected(job.key) ||
                        job.urgent || job.key == tail_key_;
    if (cache_bytes_ > CacheLimit())
    {
      EvictLocked();
      if (cache_bytes_ > CacheLimit() && !demand)
      {
        cache_bytes_ -= expected;
        if (!job.hedge && slot.article == attempt)
        {
          slot.article.reset();
          slot.bytes = 0;
        }
        attempt.reset();
        yielded = true;
        return false;
      }
    }
    cv_.notify_all();
    return true;
  }

  void OnAttemptData(const Job& job, const std::shared_ptr<Article>& attempt, const uint8_t* data,
                     size_t size)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    if (!attempt || attempt->failed || attempt->done)
      return;
    if (attempt->written + size > attempt->expected)
    {
      attempt->failed = true;
      attempt->error = "yEnc payload exceeds announced part size";
      return;
    }
    if (size > 0)
    {
      std::memcpy(attempt->data.data() + attempt->written, data, size);
      attempt->written += size;
      if (attempt->written > attempt->ready)
        attempt->ready = attempt->written;
    }
    const auto found = slots_.find(job.key);
    const bool published = found != slots_.end() && found->second.article == attempt;
    if (published)
    {
      cv_.notify_all();
      if (job.key == head_key_)
        MaybeDiscoverCuesLocked();
    }
  }

  void CompleteAttempt(const Job& job, const std::shared_ptr<Article>& attempt,
                       const NntpBodyResult& result, int pool_index)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    if (closing_.load())
    {
      ReleaseAttemptLocked(attempt);
      return;
    }
    auto found = slots_.find(job.key);
    if (attempt && attempt->superseded)
    {
      attempt->done = true;
      ReleaseAttemptLocked(attempt);
      return;
    }
    if (found != slots_.end() && found->second.state == Slot::State::Ready &&
        found->second.article != attempt)
    {
      attempt->done = true;
      ReleaseAttemptLocked(attempt);
      return;
    }
    const bool ok = !result.missing && result.ok && result.crc_ok && attempt &&
                    attempt->meta_known && !attempt->failed && attempt->written > 0 &&
                    attempt->written == attempt->expected;
    if (!ok)
    {
      std::string reason;
      if (result.missing)
        reason = "article is missing";
      else if (!result.ok)
        reason = result.error.empty() ? "bad yEnc" : result.error;
      else if (!result.crc_ok)
        reason = "bad checksum (" + std::to_string(attempt ? attempt->written : 0) +
                 " decoded, " + std::to_string(attempt ? attempt->expected : 0) + " expected)";
      else if (attempt && attempt->failed)
        reason = attempt->error.empty() ? "bad yEnc" : attempt->error;
      else if (attempt && attempt->written != attempt->expected)
        reason = "short yEnc payload (" + std::to_string(attempt->written) + "/" +
                 std::to_string(attempt->expected) + ")";
      else
        reason = "empty article";
      if (found != slots_.end())
      {
        Slot& slot = found->second;
        if (slot.article == attempt)
          slot.article.reset();
        if (attempt)
        {
          attempt->failed = true;
          attempt->done = true;
        }
        ReleaseAttemptLocked(attempt);
        if (!job.hedge)
        {
          Trace("attempt failed %d:%d: %s", job.part, job.article, reason.c_str());
          const int avoid = result.missing || pools_.size() <= 1 ? pool_index : -1;
          HandleFailureLocked(job, result.missing ? pool_index : avoid, result.missing, reason);
        }
      }
      else
      {
        ReleaseAttemptLocked(attempt);
      }
      cv_.notify_all();
      return;
    }
    attempt->done = true;
    if (found == slots_.end())
    {
      ReleaseAttemptLocked(attempt);
      return;
    }
    Slot& slot = found->second;
    if (slot.state == Slot::State::Ready)
    {
      // A hedge that lost the race, or a late duplicate.
      ReleaseAttemptLocked(attempt);
      return;
    }
    if (slot.state == Slot::State::Queued)
      UnqueueLocked(job.key, slot);
    if (slot.article && slot.article != attempt)
    {
      slot.article->failed = true;
      slot.article->done = true;
      slot.article->superseded = true;
      ReleaseAttemptLocked(slot.article);
    }
    slot.article = attempt;
    slot.state = Slot::State::Ready;
    slot.zero_filled = false;
    slot.bytes = static_cast<int64_t>(attempt->written);
    slot.hedged = false;
    slot.urgent = false;
    slot.warm = false;
    missing_run_ = 0;
    bytes_decoded_ += slot.bytes;
    if (job.side)
    {
      ++side_articles_;
      side_decoded_bytes_ += slot.bytes;
    }
    if (!stored_keys_.insert(job.key).second)
      ++refetches_;
    lru_.push_front(job.key);
    slot.lru = lru_.begin();
    slot.in_lru = true;
    EvictLocked();
    cv_.notify_all();
    job_cv_.notify_all();
    if (job.key == head_key_)
      MaybeDiscoverCuesLocked();
  }

  void AttemptRejected(const Job& job, const std::string& error, bool missing, int pool_index)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    if (closing_.load() || fatal_.load())
      return;
    if (job.hedge)
      return;
    HandleFailureLocked(job, pool_index, missing, error);
  }

  void ReleaseAttemptLocked(const std::shared_ptr<Article>& attempt)
  {
    if (!attempt || !attempt->counted)
      return;
    cache_bytes_ -= static_cast<int64_t>(attempt->data.size());
    attempt->counted = false;
  }

  void RecordBatch(Pool* pool, double elapsed, const std::vector<NntpBodyResult>& results,
                   double first_reply)
  {
    int64_t delivered = 0;
    int64_t missing = 0;
    int64_t bytes = 0;
    for (const NntpBodyResult& result : results)
    {
      if (result.missing)
      {
        ++missing;
        continue;
      }
      ++delivered;
      bytes += result.bytes;
    }
    std::lock_guard<std::mutex> lock(mutex_);
    ProviderStat& stat = provider_stats_[pool->config.label];
    stat.articles += delivered;
    stat.missing += missing;
    stat.bytes += bytes;
    stat.seconds += elapsed;
    if (first_reply > 0)
    {
      ++stat.latency_count;
      stat.latency_seconds += first_reply;
    }
    article_seconds_ += elapsed;
  }

  void RecordError(Pool* pool)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    ++provider_stats_[pool->config.label].errors;
  }

  void LogWarning(const char* where, const std::string& message)
  {
    if (fetch_error_logs_.fetch_add(1) < 12)
      Log(LogLevel::Warning, "%s: %s", where, message.c_str());
  }

  void HandleFailure(const Job& job, int pool_index, bool missing, const std::string& reason)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    HandleFailureLocked(job, pool_index, missing, reason);
  }

  void HandleFailureLocked(const Job& job, int pool_index, bool missing,
                           const std::string& reason)
  {
    if (closing_.load() || fatal_.load())
      return;
    const auto found = slots_.find(job.key);
    if (found == slots_.end())
    {
      Trace("failure %d:%d has no slot", job.part, job.article);
      return;
    }
    Slot& slot = found->second;
    if (slot.state != Slot::State::Fetching)
    {
      Trace("failure %d:%d slot state %d", job.part, job.article,
            static_cast<int>(slot.state));
      return;
    }
    if (slot.article)
    {
      slot.article->failed = true;
      ReleaseAttemptLocked(slot.article);
      slot.article.reset();
    }
    const auto& articles = plan_->parts[job.part].articles;
    const bool critical =
        job.article == 0 || static_cast<size_t>(job.article) + 1 == articles.size();
    const int limit = max_attempts_ + (critical ? 2 : 0);
    bool retry = false;
    if (missing)
    {
      if (pool_index >= 0 &&
          std::find(slot.missing_pools.begin(), slot.missing_pools.end(), pool_index) ==
              slot.missing_pools.end())
        slot.missing_pools.push_back(pool_index);
      int untried = 0;
      for (const auto& pool : pools_)
      {
        if (pool->Dead())
          continue;
        if (std::find(slot.missing_pools.begin(), slot.missing_pools.end(), pool->index_) ==
            slot.missing_pools.end())
          ++untried;
      }
      if (untried > 0 && slot.attempts < limit)
        retry = true;
      else
        FailLocked(job, reason);
    }
    else
    {
      if (slot.attempts < limit)
        retry = true;
      else
        FailLocked(job, reason);
    }
    if (retry)
    {
      slot.state = Slot::State::Queued;
      slot.avoid_pool = pool_index;
      slot.hedged = false;
      slot.fetch_started = 0;
      if (slot.side_only)
      {
        slot.urgent = false;
        slot.warm = false;
        slot.queue_distance = kSideQueueDistance;
        queue_.insert({slot.queue_distance, job.key});
      }
      else if (SeekKeep(job.key) || job.urgent)
      {
        slot.urgent = true;
        slot.warm = false;
        urgent_.push_back(Job{job.key, job.part, job.article, -1, false, false, true, false});
      }
      else
      {
        slot.urgent = false;
        slot.warm = false;
        slot.queue_distance = 0;
        queue_.insert({0, job.key});
      }
      job_cv_.notify_all();
    }
  }

  void FailLocked(const Job& job, const std::string& reason)
  {
    const auto found = slots_.find(job.key);
    if (found == slots_.end())
      return;
    Slot& slot = found->second;
    if (slot.state == Slot::State::Ready)
      return;
    const PlanPart& part = plan_->parts[job.part];
    int64_t expected = part.part_size > 0 ? part.part_size : part_sizes_[job.part].load();
    if (expected <= 0)
      expected = 1;
    auto zeros = std::make_shared<Article>();
    zeros->expected = static_cast<size_t>(expected);
    zeros->data.assign(static_cast<size_t>(expected), 0);
    zeros->written = zeros->expected;
    zeros->ready = zeros->expected;
    zeros->meta_known = true;
    zeros->done = true;
    zeros->zero_filled = true;
    zeros->counted = true;
    cache_bytes_ += expected;
    if (slot.article)
    {
      slot.article->failed = true;
      ReleaseAttemptLocked(slot.article);
    }
    slot.article = zeros;
    slot.state = Slot::State::Ready;
    slot.zero_filled = true;
    slot.bytes = expected;
    slot.urgent = false;
    slot.warm = false;
    slot.hedged = false;
    lru_.push_front(job.key);
    slot.lru = lru_.begin();
    slot.in_lru = true;
    ++missing_;
    ++missing_run_;
    if (missing_run_ > longest_run_)
      longest_run_ = missing_run_;
    if (missing_ <= 3 || missing_ % 25 == 0)
      Log(LogLevel::Warning,
          "article %d of part %d is missing (%s) - zero-filled (%lld so far)", job.article,
          part.id, reason.c_str(), static_cast<long long>(missing_));
    if (static_cast<size_t>(job.article) + 1 == part.articles.size())
      Log(LogLevel::Warning,
          "the last article of this file is missing - the end of the file was zero-filled "
          "and seeking can freeze");
    if (!plan_->hole_filling)
    {
      SetFatalLocked("this release has missing articles and gap filling is off");
    }
    else if (plan_->hole_consecutive > 0 && missing_run_ > plan_->hole_consecutive)
    {
      SetFatalLocked(std::to_string(static_cast<long long>(missing_run_)) +
                     " articles in a row are missing - the film would freeze");
    }
    else if (plan_->hole_percent > 0 && articles_attempted_.load() >= 20)
    {
      const double ratio = 100.0 * missing_ / static_cast<double>(articles_attempted_.load());
      if (ratio > plan_->hole_percent)
        SetFatalLocked("missing articles are " + std::to_string(ratio) + "% of the release");
    }
    EvictLocked();
    cv_.notify_all();
    job_cv_.notify_all();
  }

  void SetFatal(const std::string& message)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    SetFatalLocked(message);
  }

  void SetFatalLocked(const std::string& message)
  {
    if (!fatal_.exchange(true))
    {
      fatal_message_ = message;
      last_error_ = message;
      Log(LogLevel::Error, "%s", message.c_str());
    }
    cv_.notify_all();
    job_cv_.notify_all();
  }

  int64_t SlotStart(uint64_t key) const
  {
    const int part_index = PartOf(key);
    const int article = ArticleOf(key);
    const int64_t part_size = part_sizes_[part_index].load();
    const PlanPart& part = plan_->parts[part_index];
    if (part_size <= 0)
      return part.media_start;
    const int64_t start =
        part.media_start + static_cast<int64_t>(article) * part_size - part.skip;
    return start < 0 ? 0 : start;
  }

  int64_t CacheLimit() const
  {
    return cache_limit_ > 0 ? cache_limit_ : plan_->cache;
  }

  int KeepCount(int64_t part_size) const
  {
    if (part_size <= 0)
      return 0;
    const int64_t budget = std::max<int64_t>(
        part_size, std::min<int64_t>(kKeepBytes, CacheLimit() / kKeepShare));
    return static_cast<int>(
        std::min<int64_t>(kKeepArticles, (budget + part_size - 1) / part_size));
  }

  bool Protected(uint64_t key) const
  {
    return pinned_.count(key) != 0 || keep_.count(key) != 0 ||
           boundary_keep_.count(key) != 0;
  }

  // Articles worth keeping in flight when the player jumps elsewhere: the
  // article being read, the warm tail probe and the MKV index. Plain head or
  // boundary retention only protects cached data from eviction.
  bool SeekKeep(uint64_t key) const
  {
    return pinned_.count(key) != 0 || key == tail_key_ || cues_keep_.count(key) != 0;
  }

  void UnqueueLocked(uint64_t key, Slot& slot)
  {
    if (slot.state == Slot::State::Queued && !slot.urgent && !slot.warm)
      queue_.erase({slot.queue_distance, key});
    slot.urgent = false;
    slot.warm = false;
  }

  void EvictSlotLocked(std::unordered_map<uint64_t, Slot>::iterator it)
  {
    Slot& slot = it->second;
    if (slot.in_lru)
    {
      lru_.erase(slot.lru);
      slot.in_lru = false;
    }
    if (slot.article)
    {
      ReleaseAttemptLocked(slot.article);
      slot.article.reset();
    }
    slots_.erase(it);
    ++evictions_;
  }

  // Side reads (subtitle extraction, autosync, chapter pictures) must never
  // push the player's own articles out of the cache: their articles are always
  // evicted first, even when they sit inside the read-ahead window. The player
  // fetches them again by itself if it needs them.
  bool EvictSideLocked(int64_t read)
  {
    (void)read;
    for (auto entry = lru_.end(); entry != lru_.begin();)
    {
      --entry;
      const uint64_t key = *entry;
      if (Protected(key))
        continue;
      const auto found = slots_.find(key);
      if (found == slots_.end() || found->second.state != Slot::State::Ready ||
          !found->second.side_only)
        continue;
      EvictSlotLocked(found);
      return true;
    }
    return false;
  }

  void EvictLocked()
  {
    const int64_t read = read_offset_.load();
    while (cache_bytes_ > CacheLimit() && !lru_.empty())
    {
      if (EvictSideLocked(read))
        continue;
      bool removed = false;
      auto entry = lru_.end();
      while (entry != lru_.begin())
      {
        --entry;
        const uint64_t key = *entry;
        if (Protected(key))
          continue;
        const auto found = slots_.find(key);
        if (found == slots_.end() || found->second.state != Slot::State::Ready ||
            !found->second.article)
        {
          if (found != slots_.end())
            found->second.in_lru = false;
          lru_.erase(entry);
          continue;
        }
        if (SlotStart(key) + found->second.bytes > read)
          continue;
        EvictSlotLocked(found);
        removed = true;
        break;
      }
      if (!removed)
      {
        auto victim = lru_.end();
        int64_t farthest = -1;
        for (auto candidate = lru_.begin(); candidate != lru_.end(); ++candidate)
        {
          const uint64_t key = *candidate;
          if (Protected(key))
            continue;
          const auto found = slots_.find(key);
          if (found == slots_.end() || found->second.state != Slot::State::Ready)
            continue;
          const int64_t start = SlotStart(key);
          if (start > farthest)
          {
            farthest = start;
            victim = candidate;
          }
        }
        if (victim == lru_.end())
          break;
        const auto found = slots_.find(*victim);
        if (found == slots_.end())
        {
          lru_.erase(victim);
          continue;
        }
        EvictSlotLocked(found);
      }
    }
  }

  void TouchLocked(uint64_t key, Slot& slot)
  {
    if (!slot.in_lru || slot.bytes <= 0)
      return;
    lru_.erase(slot.lru);
    lru_.push_front(key);
    slot.lru = lru_.begin();
  }

  void EnqueueLocked(uint64_t key, int64_t distance)
  {
    auto result = slots_.emplace(key, Slot{});
    Slot& slot = result.first->second;
    if (!result.second)
    {
      if (slot.state == Slot::State::Ready || slot.state == Slot::State::Fetching ||
          slot.state == Slot::State::Queued)
        return;
    }
    slot.state = Slot::State::Queued;
    slot.urgent = false;
    slot.warm = false;
    slot.queue_distance = distance;
    queue_.insert({distance, key});
  }

  void EnqueueWarmLocked(uint64_t key)
  {
    auto result = slots_.emplace(key, Slot{});
    Slot& slot = result.first->second;
    if (!result.second)
    {
      if (slot.state == Slot::State::Ready || slot.state == Slot::State::Fetching)
        return;
      if (slot.state == Slot::State::Queued)
      {
        if (slot.warm || slot.urgent)
          return;
        queue_.erase({slot.queue_distance, key});
      }
    }
    slot.state = Slot::State::Queued;
    slot.urgent = false;
    slot.warm = true;
    warm_.push_back(key);
    job_cv_.notify_all();
  }

  void PromoteLocked(uint64_t key)
  {
    const auto found = slots_.find(key);
    if (found == slots_.end())
      return;
    Slot& slot = found->second;
    if (slot.state != Slot::State::Queued || slot.urgent || slot.side_only)
      return;
    if (!slot.warm)
      queue_.erase({slot.queue_distance, key});
    slot.warm = false;
    slot.urgent = true;
    urgent_.push_back(Job{key, PartOf(key), ArticleOf(key), -1, false, false, true, false});
    Trace("promote %d:%d", PartOf(key), ArticleOf(key));
    job_cv_.notify_all();
  }

  void RequeueJobs(const std::vector<Job>& jobs, bool restore_attempts, bool drop_far)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    const int64_t read = read_offset_.load();
    const int64_t limit = std::min<int64_t>(plan_->prefetch, kCancelLimitMax);
    for (const Job& job : jobs)
    {
      if (job.hedge)
        continue;
      const auto found = slots_.find(job.key);
      if (found == slots_.end())
        continue;
      Slot& slot = found->second;
      if (slot.state != Slot::State::Fetching)
        continue;
      if (slot.article)
      {
        slot.article->failed = true;
        slot.article->done = true;
        ReleaseAttemptLocked(slot.article);
        slot.article.reset();
      }
      if (restore_attempts && slot.attempts > 0)
        --slot.attempts;
      slot.fetch_started = 0.0;
      slot.fetch_pool = -1;
      slot.hedged = false;
      const int64_t start = SlotStart(job.key);
      const int64_t distance = start > read ? start - read : read - start;
      const bool protected_key = SeekKeep(job.key);
      if (drop_far && !protected_key && distance > limit)
      {
        if (slot.side_only || slot.state == Slot::State::Queued)
          UnqueueLocked(job.key, slot);
        EvictSlotLocked(found);
        continue;
      }
      slot.state = Slot::State::Queued;
      if (slot.side_only)
      {
        slot.urgent = false;
        slot.warm = false;
        slot.queue_distance = kSideQueueDistance;
        queue_.insert({slot.queue_distance, job.key});
      }
      else if (protected_key || job.urgent)
      {
        slot.urgent = true;
        slot.warm = false;
        urgent_.push_back(Job{job.key, job.part, job.article, -1, false, false, true, false});
      }
      else
      {
        slot.urgent = false;
        slot.warm = false;
        slot.queue_distance = distance;
        queue_.insert({distance, job.key});
      }
    }
    job_cv_.notify_all();
  }

  void OnSeek(int64_t offset)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    ++seek_epoch_;
    read_offset_.store(offset);
    seek_boost_until_ = Now() + kSeekBoostSeconds;
    seek_burst_until_ = Now() + kSeekBurstSeconds;
    const int64_t limit = std::min<int64_t>(plan_->prefetch, kCancelLimitMax);
    for (auto& item : active_batches_)
    {
      auto& batch = item.second;
      if (!batch || batch->cancelled.load())
        continue;
      bool keep = false;
      for (uint64_t key : batch->keys)
      {
        if (SeekKeep(key))
        {
          keep = true;
          break;
        }
        const int64_t start = SlotStart(key);
        const int64_t distance = start > offset ? start - offset : offset - start;
        if (distance <= limit)
        {
          keep = true;
          break;
        }
      }
      if (!keep)
      {
        batch->cancelled.store(true);
        // Abort under the lock: the worker resets batch->connection before
        // releasing the socket, so an idle pooled socket is never shut down.
        if (batch->connection)
          batch->connection->Abort();
      }
    }
    CancelFarLocked(offset, limit);
    job_cv_.notify_all();
  }

  void CancelFarLocked(int64_t offset, int64_t limit)
  {
    for (auto entry = slots_.begin(); entry != slots_.end();)
    {
      Slot& slot = entry->second;
      if (slot.state != Slot::State::Queued || SeekKeep(entry->first))
      {
        ++entry;
        continue;
      }
      const int part_index = PartOf(entry->first);
      const int article = ArticleOf(entry->first);
      const int64_t part_size = part_sizes_[part_index].load();
      const PlanPart& part = plan_->parts[part_index];
      int64_t start = part.media_start;
      if (part_size > 0)
        start += static_cast<int64_t>(article) * part_size - part.skip;
      if (start < 0)
        start = 0;
      const int64_t distance = start > offset ? start - offset : offset - start;
      if (distance > limit)
      {
        UnqueueLocked(entry->first, slot);
        entry = slots_.erase(entry);
        continue;
      }
      ++entry;
    }
  }

  void ScheduleAhead(int part_index, int start, int count)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    if (closing_.load() || fatal_.load())
      return;
    const PlanPart& part = plan_->parts[part_index];
    const int64_t part_size = part_sizes_[part_index].load();
    const int64_t read = read_offset_.load();
    const int begin = std::max(0, start);
    const int end = static_cast<int>(
        std::min<int64_t>(static_cast<int64_t>(begin) + count,
                          static_cast<int64_t>(part.articles.size())));
    bool queued = false;
    for (int index = begin; index < end; ++index)
    {
      const uint64_t key = MakeKey(part_index, index);
      int64_t offset =
          part_size > 0 ? part.media_start + static_cast<int64_t>(index) * part_size - part.skip
                        : part.media_start;
      if (offset < 0)
        offset = 0;
      const int64_t distance = offset > read ? offset - read : 0;
      auto existing = slots_.find(key);
      if (existing != slots_.end())
      {
        // A side read (autosync) may have queued or fetched an article the
        // player's read-ahead window needs: the player takes it over, so it is
        // fetched now (not at the side queue) and no longer evicted first.
        Slot& slot = existing->second;
        if (slot.side_only)
        {
          if (slot.state == Slot::State::Queued && !slot.urgent && !slot.warm)
          {
            queue_.erase({slot.queue_distance, key});
            slot.side_only = false;
            slot.queue_distance = distance;
            queue_.insert({distance, key});
            queued = true;
          }
          else if (slot.state == Slot::State::Ready || slot.state == Slot::State::Fetching)
          {
            slot.side_only = false;
          }
        }
        continue;
      }
      EnqueueLocked(key, distance);
      queued = true;
    }
    if (queued)
      job_cv_.notify_all();
  }

  void ScheduleNextPart(int part_index, int64_t remaining)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    if (closing_.load() || fatal_.load())
      return;
    const int next = part_index + 1;
    if (next >= static_cast<int>(plan_->parts.size()))
      return;
    const int64_t trigger =
        std::min<int64_t>(plan_->prefetch, std::max<int64_t>(8 * 1024 * 1024, CacheLimit() / 4));
    if (remaining > trigger)
      return;
    if (!head_logged_[next])
    {
      head_logged_[next] = 1;
      Log(LogLevel::Info, "part %d: head prefetch started %.0f MB before the boundary",
          plan_->parts[next].id, remaining / 1048576.0);
    }
    if (boundary_part_.load() != next)
    {
      boundary_keep_.clear();
      boundary_part_.store(next);
    }
    SchedulePartHeadLocked(next);
    const int64_t part_size = part_sizes_[next].load();
    if (part_size > 0)
    {
      const int64_t budget = std::min<int64_t>(
          kBoundaryKeepBytes, std::max<int64_t>(part_size, plan_->prefetch / 4));
      const int count = static_cast<int>(std::min<int64_t>(
          (budget + part_size - 1) / part_size,
          static_cast<int64_t>(plan_->parts[next].articles.size())));
      for (int index = 0; index < count; ++index)
        boundary_keep_.insert(MakeKey(next, index));
    }
    else
    {
      boundary_keep_.insert(MakeKey(next, 0));
    }
  }

  void SchedulePartHeadLocked(int part_index)
  {
    const PlanPart& part = plan_->parts[part_index];
    if (part.length <= 0 || part.articles.empty())
      return;
    const int64_t part_size = part_sizes_[part_index].load();
    if (part_size <= 0)
    {
      EnqueueWarmLocked(MakeKey(part_index, 0));
      return;
    }
    const int64_t head_bytes = std::min<int64_t>(
        std::min<int64_t>(CacheLimit() / 5, plan_->prefetch / 2), kHardPrefetchBytes);
    int count = static_cast<int>((head_bytes + part_size - 1) / part_size);
    count = std::min(count, static_cast<int>(part.articles.size()));
    count = std::min(count, std::max(8, (workers_ + urgent_workers_) * pipeline_));
    if (count <= 0)
      return;
    const int64_t read = read_offset_.load();
    for (int index = 0; index < count; ++index)
    {
      int64_t offset = part.media_start + static_cast<int64_t>(index) * part_size - part.skip;
      if (offset < 0)
        offset = 0;
      EnqueueLocked(MakeKey(part_index, index), offset > read ? offset - read : 0);
    }
    job_cv_.notify_all();
  }

  int Lookahead(int part_index, int64_t remaining) const
  {
    const PlanPart& part = plan_->parts[part_index];
    const int64_t part_size = part_sizes_[part_index].load();
    if (part_size <= 0)
      return 2;
    const int64_t needed = (remaining + part_size - 1) / part_size;
    int64_t wanted;
    if (needed >= workers_)
      wanted = std::max<int64_t>(plan_->prefetch / part_size + 1,
                                 static_cast<int64_t>(workers_ + urgent_workers_) * pipeline_ +
                                     kWorkerMargin);
    else
      wanted = needed + kWorkerMargin;
    wanted = std::min<int64_t>(wanted, std::max<int64_t>(2, kHardPrefetchBytes / part_size));
    const int64_t reserve = keep_reserve_ > 0 ? keep_reserve_ : 1;
    wanted = std::min<int64_t>(wanted, std::max<int64_t>(2, CacheLimit() / part_size - reserve));
    return static_cast<int>(std::max<int64_t>(
        2, std::min<int64_t>(wanted, static_cast<int64_t>(part.articles.size()))));
  }

  void OnPartSizeLearnedLocked(int part_index)
  {
    if (cues_pending_ && cues_offset_ >= 0)
      ScheduleCuesLocked(cues_offset_);
    if (part_index == tail_part_ && tail_key_ == UINT64_MAX)
      WarmTailForPartLocked(part_index);
    const PlanPart& part = plan_->parts[part_index];
    if (part.media_start <= read_offset_.load() + plan_->prefetch * 2)
      SchedulePartHeadLocked(part_index);
    cv_.notify_all();
  }

  void ScheduleCuesLocked(int64_t cues)
  {
    cues_pending_ = false;
    const int64_t storage = plan_->crypto ? plan_->crypto_shift + cues : cues;
    int64_t local = 0;
    const int part_index = Locate(storage, local);
    if (part_index < 0)
      return;
    const PlanPart& part = plan_->parts[part_index];
    const int64_t part_size = part_sizes_[part_index].load();
    if (part_size <= 0)
    {
      cues_pending_ = true;
      if (part_index == tail_part_ ||
          part.media_start <= read_offset_.load() + plan_->prefetch * 2)
        EnqueueWarmLocked(MakeKey(part_index, 0));
      return;
    }
    const int64_t volume_position = part.skip + (storage - part.media_start);
    const int64_t index = volume_position / part_size;
    if (index < 0 || index >= static_cast<int64_t>(part.articles.size()))
      return;
    int scheduled = 0;
    for (int offset = 0; offset < 2 && index + offset < static_cast<int64_t>(part.articles.size());
         ++offset)
    {
      const uint64_t key = MakeKey(part_index, static_cast<int>(index + offset));
      keep_.insert(key);
      cues_keep_.insert(key);
      EnqueueWarmLocked(key);
      ++scheduled;
    }
    Log(LogLevel::Info, "mkv index: warming %d article(s) at part %d:%lld", scheduled, part.id,
        static_cast<long long>(index));
  }

  bool IsMkvPlan() const
  {
    if (plan_->container == "mkv")
      return true;
    const std::string low = Lower(plan_->name);
    return low.size() >= 4 && low.compare(low.size() - 4, 4, ".mkv") == 0;
  }

  void MaybeDiscoverCuesLocked()
  {
    if (plan_->crypto)
      return;  // the head article is ciphertext, there is no MKV index to read there
    if (cues_offset_ >= 0 || cues_parse_done_ || !IsMkvPlan() || head_key_ == UINT64_MAX)
      return;
    const auto found = slots_.find(head_key_);
    if (found == slots_.end())
      return;
    const auto& article = found->second.article;
    if (!article || article->failed || !article->meta_known)
      return;
    if (static_cast<int64_t>(article->ready) <= head_inside_)
      return;
    const int64_t available = static_cast<int64_t>(article->ready) - head_inside_;
    if (available < static_cast<int64_t>(kCuesParseBytes) && !article->done)
      return;
    int64_t cues = 0;
    const int status =
        FindMkvCuesOffset(article->data.data() + head_inside_, static_cast<size_t>(available), cues);
    if (status < 0)
    {
      cues_parse_done_ = true;
      return;
    }
    if (status == 0)
      return;
    if (cues <= 0 || cues >= plan_->length)
    {
      cues_parse_done_ = true;
      return;
    }
    cues_offset_ = cues;
    cues_parse_done_ = true;
    Log(LogLevel::Info, "mkv index: cues at %.2f GB, warming it early",
        cues / 1073741824.0);
    ScheduleCuesLocked(cues);
  }

  size_t ReadArticleBytes(int part_index, int article, int64_t inside, int64_t want, bool side,
                          uint8_t* dest, bool& partial, bool& short_article)
  {
    const uint64_t key = MakeKey(part_index, article);
    const double started = Now();
    bool waited_once = false;
    std::unique_lock<std::mutex> lock(mutex_);
    auto cleanup_pin = [&]()
    {
      if (!side && key != tail_key_)
        pinned_.erase(key);
    };
    auto account_wait = [&]()
    {
      if (!waited_once || side)
        return;
      const double waited = Now() - started;
      if (waited > 0.1)
      {
        ++cache_waits_;
        wait_seconds_ += waited;
        if (waited > wait_seconds_max_)
          wait_seconds_max_ = waited;
      }
      if (waited > 2.5 && slow_reads_.fetch_add(1) < 8)
        Log(LogLevel::Warning, "read waited %.1fs for article %d of part %d (%lld MB decoded so far)",
            waited, article, plan_->parts[part_index].id,
            static_cast<long long>(bytes_decoded_ / 1048576));
    };

    for (;;)
    {
      if (closing_.load() || fatal_.load())
      {
        cleanup_pin();
        return 0;
      }
      auto found = slots_.find(key);
      if (found == slots_.end())
      {
        EnqueueLocked(key, side ? kSideQueueDistance : 0);
        found = slots_.find(key);
        if (found == slots_.end())
          continue;
        found->second.side_only = side;
        job_cv_.notify_all();
      }
      Slot& slot = found->second;
      if (!side && slot.side_only)
        slot.side_only = false;
      if (slot.state == Slot::State::Ready)
      {
        auto article_ptr = slot.article;
        if (!article_ptr)
        {
          cleanup_pin();
          return 0;
        }
        if (inside >= static_cast<int64_t>(article_ptr->data.size()))
        {
          short_article = true;
          cleanup_pin();
          return 0;
        }
        const int64_t avail =
            std::min<int64_t>(static_cast<int64_t>(article_ptr->data.size()) - inside, want);
        if (!side)
        {
          TouchLocked(key, slot);
          if (!waited_once)
            ++cache_hits_;
        }
        if (!side && waited_once)
          Trace("read %d:%d ready after %.2fs", plan_->parts[part_index].id, article,
                Now() - started);
        account_wait();
        cleanup_pin();
        lock.unlock();
        std::memcpy(dest, article_ptr->data.data() + inside, static_cast<size_t>(avail));
        partial = false;
        return static_cast<size_t>(avail);
      }

      if (!side)
      {
        if (slot.state == Slot::State::Queued)
          PromoteLocked(key);
        pinned_.insert(key);
      }
      auto article_ptr = slot.article;
      if (article_ptr && !article_ptr->failed && article_ptr->meta_known)
      {
        const int64_t expected = static_cast<int64_t>(article_ptr->expected);
        if (inside >= expected)
        {
          short_article = true;
          cleanup_pin();
          return 0;
        }
        const int64_t ready = static_cast<int64_t>(article_ptr->ready);
        if (ready > inside)
        {
          const int64_t avail = std::min<int64_t>(ready - inside, want);
          // The last bytes of an article are handed out only after the yEnc
          // trailer/CRC has arrived; earlier chunks stream right away.
          if (!(inside + avail >= expected && !article_ptr->done))
          {
            if (waited_once)
              Trace("read %d:%d progressive after %.2fs (%lld/%lld)", plan_->parts[part_index].id,
                    article, Now() - started, static_cast<long long>(inside + avail),
                    static_cast<long long>(expected));
            account_wait();
            cleanup_pin();
            lock.unlock();
            std::memcpy(dest, article_ptr->data.data() + inside, static_cast<size_t>(avail));
            partial = (avail < want) && (inside + avail < expected);
            return static_cast<size_t>(avail);
          }
        }
      }

      cv_.wait(lock,
               [&]()
               {
                 if (closing_.load() || fatal_.load())
                   return true;
                 auto current = slots_.find(key);
                 if (current == slots_.end())
                   return true;
                 const Slot& current_slot = current->second;
                 if (current_slot.state == Slot::State::Ready)
                   return true;
                 const auto& art = current_slot.article;
                 if (art && !art->failed && art->meta_known)
                 {
                   const int64_t expected = static_cast<int64_t>(art->expected);
                   if (inside >= expected)
                     return true;
                   const int64_t ready = static_cast<int64_t>(art->ready);
                   if (ready > inside)
                   {
                     const int64_t avail = std::min<int64_t>(ready - inside, want);
                     if (!(inside + avail >= expected && !art->done))
                       return true;
                   }
                 }
                 return false;
               });
      waited_once = true;
    }
  }

  int64_t ReadRange(int64_t offset, uint8_t* dest, size_t size, bool side, bool index_tail = false)
  {
    size_t done = 0;
    int64_t position = offset;
    while (done < size && position < plan_->extent)
    {
      int64_t local = 0;
      const int part_index = Locate(position, local);
      if (part_index < 0)
        break;
      const PlanPart& part = plan_->parts[part_index];
      const int64_t end_of_part = part.media_start + part.length;
      const int64_t remaining = std::min(plan_->extent - position, end_of_part - position);
      const int64_t room = std::min<int64_t>(static_cast<int64_t>(size - done), remaining);
      if (room <= 0)
      {
        position = end_of_part;
        continue;
      }
      if (!EnsurePartSize(part_index, side))
      {
        if (side)
          return done > 0 ? static_cast<int64_t>(done) : -1;
        SetFatal("cannot determine the article size for this part");
        return done > 0 ? static_cast<int64_t>(done) : -1;
      }
      if (!side && boundary_part_.load() >= 0 && part_index >= boundary_part_.load())
      {
        std::lock_guard<std::mutex> lock(mutex_);
        if (boundary_part_.load() >= 0 && part_index >= boundary_part_.load())
        {
          boundary_keep_.clear();
          boundary_part_.store(-1);
        }
      }
      const int64_t part_size = part_sizes_[part_index].load();
      const int64_t volume_position = part.skip + (position - part.media_start);
      const int64_t index = volume_position / part_size;
      if (index >= static_cast<int64_t>(part.articles.size()))
      {
        position = end_of_part;
        continue;
      }
      if (!side && !index_tail)
      {
        int window = Lookahead(part_index, end_of_part - position);
        if (articles_attempted_.load() < 4)
          window = std::min(window, std::max(2, std::min(8, workers_)));
        ScheduleAhead(part_index, static_cast<int>(index) + 1, window);
        ScheduleNextPart(part_index, end_of_part - position);
      }
      const int64_t inside = volume_position - index * part_size;
      bool partial = false;
      bool short_article = false;
      const size_t take = ReadArticleBytes(part_index, static_cast<int>(index), inside, room, side,
                                           dest + done, partial, short_article);
      if (take == 0)
      {
        if (closing_.load() || fatal_.load())
          return done > 0 ? static_cast<int64_t>(done) : -1;
        if (short_article)
        {
          int64_t next = part.media_start + (index + 1) * part_size - part.skip;
          if (index + 1 >= static_cast<int64_t>(part.articles.size()))
            next = end_of_part;
          if (next <= position)
            next = position + 1;
          position = std::min(next, end_of_part);
        }
        continue;
      }
      if (!side && !first_read_logged_.exchange(true))
      {
        const int64_t centiseconds = static_cast<int64_t>((Now() - started_at_) * 100.0);
        first_read_cs_.store(centiseconds);
        Log(LogLevel::Info, "first byte after %.1f s", centiseconds / 100.0);
      }
      if (!side && seek_pending_.exchange(false))
        Log(LogLevel::Info, "seek to %.2f GB: first byte in %.1f s",
            PlainOf(offset) / 1073741824.0, Now() - seek_started_);
      done += take;
      position += take;
      if (!side)
        read_offset_.store(position);
      if (partial)
        break;
    }
    return static_cast<int64_t>(done);
  }

  bool EnsurePartSize(int part_index, bool side = false)
  {
    if (part_sizes_[part_index].load() > 0)
      return true;
    const uint64_t key = MakeKey(part_index, 0);
    std::unique_lock<std::mutex> lock(mutex_);
    auto cleanup_pin = [&]()
    {
      if (!side && key != tail_key_)
        pinned_.erase(key);
    };
    for (;;)
    {
      if (closing_.load() || fatal_.load())
      {
        cleanup_pin();
        return false;
      }
      if (part_sizes_[part_index].load() > 0)
      {
        cleanup_pin();
        return true;
      }
      auto found = slots_.find(key);
      if (found == slots_.end())
      {
        EnqueueLocked(key, side ? kSideQueueDistance : 0);
        found = slots_.find(key);
        if (found == slots_.end())
          continue;
        found->second.side_only = side;
        job_cv_.notify_all();
      }
      Slot& slot = found->second;
      if (!side && slot.side_only)
        slot.side_only = false;
      if (slot.state == Slot::State::Ready && slot.zero_filled)
      {
        cleanup_pin();
        return false;
      }
      if (!side)
      {
        if (slot.state == Slot::State::Queued)
          PromoteLocked(key);
        pinned_.insert(key);
      }
      cv_.wait(lock,
               [&]()
               {
                 if (closing_.load() || fatal_.load())
                   return true;
                 if (part_sizes_[part_index].load() > 0)
                   return true;
                 auto current = slots_.find(key);
                 if (current == slots_.end())
                   return true;
                 return current->second.state == Slot::State::Ready &&
                        current->second.zero_filled;
               });
      if (part_sizes_[part_index].load() > 0)
      {
        cleanup_pin();
        return true;
      }
      if (closing_.load() || fatal_.load())
      {
        cleanup_pin();
        return false;
      }
      auto current = slots_.find(key);
      if (current != slots_.end() && current->second.state == Slot::State::Ready &&
          current->second.zero_filled)
      {
        cleanup_pin();
        return false;
      }
    }
  }

  void PinHead()
  {
    if (plan_->parts.empty() || plan_->parts[0].articles.empty())
      return;
    const int64_t part_size = part_sizes_[0].load();
    const int articles = static_cast<int>(plan_->parts[0].articles.size());
    int cache_head = std::min(kHeadCacheArticles, articles);
    if (part_size > 0 && CacheLimit() > 0)
      cache_head = std::min(cache_head,
                            std::max(1, static_cast<int>((CacheLimit() / 8) / part_size)));
    const int count =
        std::max(std::min(KeepCount(part_size), articles), cache_head);
    if (count <= 0)
      return;
    std::lock_guard<std::mutex> lock(mutex_);
    head_keep_ = count;
    for (int index = 0; index < count; ++index)
      keep_.insert(MakeKey(0, index));
  }

  void WarmTail()
  {
    int part_index = -1;
    for (int index = static_cast<int>(plan_->parts.size()) - 1; index >= 0; --index)
    {
      if (plan_->parts[index].length > 0)
      {
        part_index = index;
        break;
      }
    }
    if (part_index < 0)
      return;
    std::lock_guard<std::mutex> lock(mutex_);
    tail_part_ = part_index;
    if (part_sizes_[part_index].load() > 0)
    {
      WarmTailForPartLocked(part_index);
    }
    else
    {
      // Learn the stride from the first article of the last part without
      // blocking the open; WarmTailForPartLocked queues the index afterwards.
      EnqueueWarmLocked(MakeKey(part_index, 0));
    }
  }

  void WarmTailForPartLocked(int part_index)
  {
    if (part_index != tail_part_ || tail_key_ != UINT64_MAX)
      return;
    const PlanPart& part = plan_->parts[part_index];
    const int64_t part_size = part_sizes_[part_index].load();
    if (part_size <= 0 || part.length <= 0)
      return;
    const int64_t volume = part.skip + part.length - 1;
    const int total = static_cast<int>(part.articles.size());
    int64_t last = volume / part_size;
    if (last >= total)
      last = total - 1;
    if (last < 0)
      return;
    const int count = std::min(KeepCount(part_size), static_cast<int>(last) + 1);
    const int first = static_cast<int>(last) - count + 1;
    const uint64_t last_key = MakeKey(part_index, static_cast<int>(last));
    tail_keep_ = count;
    for (int index = first; index <= static_cast<int>(last); ++index)
      keep_.insert(MakeKey(part_index, index));
    tail_key_ = last_key;
    EnqueueWarmLocked(last_key);
    job_cv_.notify_all();
  }

  int Locate(int64_t offset, int64_t& local) const
  {
    for (size_t index = 0; index < plan_->parts.size(); ++index)
    {
      const PlanPart& part = plan_->parts[index];
      if (part.length <= 0)
        continue;
      if (offset < part.media_start + part.length)
      {
        local = offset - part.media_start;
        return static_cast<int>(index);
      }
    }
    return -1;
  }

  void LogStats()
  {
    StreamStats stats = Stats();
    if (stats.articles <= 0)
      return;
    const double wall = started_at_ > 0 ? Now() - started_at_ : 0.0;
    const double megabytes = stats.bytes / 1048576.0;
    const double average = stats.article_seconds * 1000.0 / stats.articles;
    const double fetched = wall > 0.1 ? megabytes / wall : 0.0;
    int64_t read_bytes = 0;
    int64_t side_bytes = 0;
    int64_t side_reads = 0;
    int64_t hits = 0;
    int64_t waits = 0;
    int64_t evictions = 0;
    int64_t refetches = 0;
    double wait_seconds = 0;
    double wait_max = 0;
    double decode_seconds = 0;
    int64_t decoded_articles = 0;
    int64_t cancellations = 0;
    {
      std::lock_guard<std::mutex> lock(mutex_);
      read_bytes = read_bytes_.load();
      side_bytes = side_bytes_.load();
      side_reads = side_reads_.load();
      hits = cache_hits_;
      waits = cache_waits_;
      wait_seconds = wait_seconds_;
      wait_max = wait_seconds_max_;
      evictions = evictions_;
      refetches = refetches_;
      decode_seconds = decode_seconds_;
      decoded_articles = decoded_articles_;
      cancellations = cancellations_;
    }
    const double served = wall > 0.1 ? read_bytes / 1048576.0 / wall : 0.0;
    const double decode_average =
        decoded_articles > 0 ? decode_seconds * 1000.0 / decoded_articles : 0.0;
    std::string providers;
    for (const auto& item : stats.providers)
    {
      const double speed =
          item.second.seconds > 0 ? item.second.bytes / item.second.seconds / 1048576.0 : 0.0;
      char entry[160] = {};
      std::snprintf(entry, sizeof(entry), "%s %lld (%.1f MB/s)", item.first.c_str(),
                    static_cast<long long>(item.second.articles), speed);
      if (!providers.empty())
        providers += ", ";
      providers += entry;
    }
    Log(LogLevel::Info,
        "stream closed: %lld articles, %lld missing, %.1f MB decoded, %.1f MB/s fetched, "
        "%.0f ms/article%s%s",
        static_cast<long long>(stats.articles), static_cast<long long>(stats.missing), megabytes,
        fetched, average, providers.empty() ? "" : "; ", providers.c_str());
    Log(LogLevel::Info,
        "stream stats: %.1f MB served in %.1f s (%.1f MB/s), first byte %.1f s, %lld waits "
        "%.1f s (max %.1f s), %lld evictions, %lld refetches, %lld cache hits, decode %.1f "
        "ms/article, %lld extra reads %.1f MB, side-fetched %lld articles %.1f MB, "
        "cache %.0f MB, %lld seek cancels, %lld hedges",
        read_bytes / 1048576.0, wall, served, first_read_cs_.load() / 100.0,
        static_cast<long long>(waits), wait_seconds, wait_max,
        static_cast<long long>(evictions), static_cast<long long>(refetches),
        static_cast<long long>(hits), decode_average,
        static_cast<long long>(side_reads), side_bytes / 1048576.0,
        static_cast<long long>(stats.side_articles), stats.side_decoded_bytes / 1048576.0,
        CacheLimit() / 1048576.0, static_cast<long long>(cancellations),
        static_cast<long long>(hedges_started_));
    if (stats_sink_)
      stats_sink_(*plan_, stats);
  }

  void DoClose()
  {
    Trace("close begin, active workers %d", active_workers_.load());
    closing_.store(true);
    job_cv_.notify_all();
    cv_.notify_all();
    for (const auto& pool : pools_)
      pool->Shutdown();
    for (const auto& pool : side_pools_)
      pool->Shutdown();
    Trace("close pools shut down, active workers %d", active_workers_.load());

    for (int waited = 0; waited < 1500 && active_workers_.load() > 0; waited += 10)
      std::this_thread::sleep_for(std::chrono::milliseconds(10));

    std::vector<std::thread> threads;
    {
      std::lock_guard<std::mutex> lock(mutex_);
      threads.swap(threads_);
    }
    const bool stopped = active_workers_.load() <= 0;
    Trace("close threads %zu, active workers %d, stopped %d", threads.size(),
          active_workers_.load(), stopped ? 1 : 0);
    for (auto& thread : threads)
    {
      if (!thread.joinable())
        continue;
      if (stopped)
        thread.join();
      else
        thread.detach();
    }
    Trace("close threads handled");
    LogStats();
    if (stopped)
    {
      std::lock_guard<std::mutex> lock(mutex_);
      queue_.clear();
      urgent_.clear();
      warm_.clear();
      hedges_.clear();
      active_batches_.clear();
      slots_.clear();
      lru_.clear();
      pinned_.clear();
      keep_.clear();
      cues_keep_.clear();
      boundary_keep_.clear();
      cache_bytes_ = 0;
    }
  }

  std::shared_ptr<const Plan> plan_;
  std::vector<std::atomic<int64_t>> part_sizes_;
  std::vector<char> head_logged_;
  mutable std::mutex mutex_;
  std::condition_variable cv_;
  std::condition_variable job_cv_;
  std::atomic<bool> closing_{false};
  std::atomic<bool> fatal_{false};
  std::atomic<int64_t> read_offset_{0};
  std::atomic<int64_t> last_read_{-1};
  std::atomic<bool> tail_probe_done_{false};
  std::atomic<int64_t> articles_attempted_{0};
  std::atomic<int> active_workers_{0};
  std::atomic<int> next_worker_id_{0};
  std::atomic<int> fetch_error_logs_{0};
  std::atomic<int> slow_reads_{0};
  bool started_ = false;
  std::string fatal_message_;
  std::string last_error_;
  uint64_t tail_key_ = UINT64_MAX;
  int tail_part_ = -1;
  uint64_t head_key_ = UINT64_MAX;
  int64_t head_inside_ = 0;
  int64_t cues_offset_ = -1;
  bool cues_parse_done_ = false;
  bool cues_pending_ = false;
  std::atomic<int> boundary_part_{-1};
  std::unordered_map<uint64_t, Slot> slots_;
  std::list<uint64_t> lru_;
  int64_t cache_bytes_ = 0;
  std::set<QueueEntry, QueueOrder> queue_;
  std::deque<Job> urgent_;
  std::deque<uint64_t> warm_;
  std::deque<Job> hedges_;
  std::unordered_map<uint64_t, std::shared_ptr<ActiveBatch>> active_batches_;
  uint64_t next_batch_id_ = 1;
  uint64_t seek_epoch_ = 0;
  std::unordered_set<uint64_t> pinned_;
  std::unordered_set<uint64_t> keep_;
  std::unordered_set<uint64_t> cues_keep_;
  std::unordered_set<uint64_t> boundary_keep_;
  int head_keep_ = 0;
  int tail_keep_ = 0;
  std::vector<std::unique_ptr<Pool>> pools_;
  std::vector<std::thread> threads_;
  std::once_flag close_once_;
  int workers_ = 1;
  int urgent_workers_ = 0;
  int pipeline_ = 2;
  int max_attempts_ = 4;
  int64_t missing_ = 0;
  int64_t missing_run_ = 0;
  int64_t longest_run_ = 0;
  int64_t bytes_decoded_ = 0;
  int64_t side_articles_ = 0;
  int64_t side_decoded_bytes_ = 0;
  double article_seconds_ = 0;
  std::map<std::string, ProviderStat> provider_stats_;
  StatsSink stats_sink_;
  PositionSink position_sink_;
  std::atomic<int> side_limit_{kSideMaxActive};
  int side_workers_ = 0;
  std::vector<std::unique_ptr<Pool>> side_pools_;
  int64_t last_pos_sent_ = -1;
  double last_pos_time_ = -1.0;
  int64_t cache_limit_ = 0;
  int64_t keep_reserve_ = 0;
  double started_at_ = 0;
  double seek_started_ = 0;
  double seek_boost_until_ = 0;
  double seek_burst_until_ = 0;
  int burst_active_ = 0;
  std::atomic<bool> first_read_logged_{false};
  std::atomic<bool> seek_pending_{false};
  std::atomic<int64_t> first_read_cs_{0};
  std::atomic<int64_t> read_bytes_{0};
  std::atomic<int64_t> side_bytes_{0};
  std::atomic<int64_t> side_reads_{0};
  int64_t cache_hits_ = 0;
  int64_t cache_waits_ = 0;
  double wait_seconds_ = 0;
  double wait_seconds_max_ = 0;
  int64_t evictions_ = 0;
  int64_t refetches_ = 0;
  int64_t cancellations_ = 0;
  int64_t hedges_started_ = 0;
  int hedge_logs_ = 0;
  int boost_logs_ = 0;
  double decode_seconds_ = 0;
  int64_t decoded_articles_ = 0;
  std::unordered_set<uint64_t> stored_keys_;
};

Stream::Stream(std::shared_ptr<const Plan> plan)
  : impl_(std::make_shared<Impl>(std::move(plan)))
{
}

Stream::~Stream()
{
  if (impl_)
    impl_->Close();
}

void Stream::ApplyHints(const std::vector<int64_t>& part_sizes, int64_t cues_offset)
{
  if (impl_)
    impl_->ApplyHints(part_sizes, cues_offset);
}

bool Stream::Start(std::string& error)
{
  if (!impl_)
  {
    error = "no plan";
    return false;
  }
  const bool started = impl_->Start(error);
  if (!started)
    impl_->Close();
  return started;
}

bool Stream::Usable() const
{
  return impl_ ? impl_->Usable() : false;
}

void Stream::Close()
{
  if (impl_)
    impl_->Close();
}

void Stream::PrimeFirstArticle(std::vector<uint8_t> data)
{
  if (impl_)
    impl_->PrimeFirstArticle(std::move(data));
}

void Stream::PrimeArticle(int index, std::vector<uint8_t> data)
{
  if (impl_)
    impl_->PrimeArticle(index, std::move(data));
}

void Stream::PrimeArticleAt(int part, int index, std::vector<uint8_t> data)
{
  if (impl_)
    impl_->PrimeArticleAt(part, index, std::move(data));
}

void Stream::SetStatsSink(StatsSink sink)
{
  if (impl_)
    impl_->SetStatsSink(std::move(sink));
}

void Stream::SetPositionSink(PositionSink sink)
{
  if (impl_)
    impl_->SetPositionSink(std::move(sink));
}

void Stream::SetSideLimit(int limit)
{
  if (impl_)
    impl_->SetSideLimit(limit);
}

void Stream::TrimSidePools()
{
  if (impl_)
    impl_->TrimSidePools();
}

int64_t Stream::Length() const
{
  return impl_ ? impl_->Length() : 0;
}

int64_t Stream::Read(int64_t offset, uint8_t* dest, size_t size, bool lead)
{
  return impl_ ? impl_->Read(offset, dest, size, lead) : -1;
}

StreamStats Stream::Stats() const
{
  return impl_ ? impl_->Stats() : StreamStats();
}

std::string Stream::LastError() const
{
  return impl_ ? impl_->LastError() : std::string("no stream");
}

}  // namespace engine
