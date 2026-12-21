#include "nntp.h"

#include "common.h"

#include <algorithm>
#include <chrono>
#include <cstring>

namespace engine
{

namespace
{
constexpr size_t kRecvChunk = 64 * 1024;
constexpr size_t kMaxLine = 64 * 1024;
constexpr const char* kBodyEnd = "\r\n.\r\n";

bool HasAny(const std::string& text, std::initializer_list<const char*> words)
{
  for (const char* word : words)
    if (text.find(word) != std::string::npos)
      return true;
  return false;
}

bool IsTooMany(int code, const std::string& text)
{
  if (code != 400 && code != 481 && code != 482 && code != 502)
    return false;
  const std::string low = Lower(text);
  return HasAny(low, {"too many", "connection", "limit", "session", "max"});
}

std::string Explain(int code, const std::string& text)
{
  const std::string low = Lower(text);
  if (HasAny(low, {"too many", "connection", "limit", "session", "max"}))
    return "the connection limit is reached - close other Usenet programs or lower the "
           "connections setting";
  if (HasAny(low, {"auth", "password", "passwd", "login", "credential", "invalid", "incorrect",
                   "failed", "unknown user", "rejected"}))
    return "the username or password was refused";
  if (HasAny(low, {"access", "permission", "not allowed", "blocked", "banned", "disabled",
                   "expired", "not permitted"}))
    return "this account is not allowed to connect";
  if (code == 481 || code == 482)
    return "the username or password was refused";
  if (code == 502)
    return "the server refused the session - check the username, the password and the IP";
  return "the login was refused";
}

std::string Angle(const std::string& message_id)
{
  std::string clean = Trim(message_id);
  if (!clean.empty() && clean.front() == '<')
    clean.erase(clean.begin());
  if (!clean.empty() && clean.back() == '>')
    clean.pop_back();
  return "<" + clean + ">";
}

bool IsMissing(int code)
{
  return code == 420 || code == 423 || code == 430;
}
}  // namespace

NntpConnection::NntpConnection(const ServerConfig& server, int timeout,
                               const std::string& cacert)
  : timeout_(timeout > 0 ? timeout : 20)
{
  std::string error;
  transport_ = server.tls ? ConnectTls(server.host, server.port, timeout, cacert, error)
                          : ConnectTcp(server.host, server.port, timeout, error);
  if (!transport_)
    throw NntpError("cannot connect to " + server.host + ": " + error);

  auto greeting = Reply();
  greeting_ = greeting.second;
  if (greeting.first != 200 && greeting.first != 201)
  {
    Abort();
    const std::string reason = "server said " + std::to_string(greeting.first) + " " +
                               greeting.second.substr(0, 80);
    if (IsTooMany(greeting.first, greeting.second))
      throw NntpTooManyError(reason + " - " + Explain(greeting.first, greeting.second),
                             greeting.first);
    throw NntpAuthError(reason + " - " + Explain(greeting.first, greeting.second),
                        greeting.first);
  }

  if (!server.user.empty())
  {
    auto reply = Command("AUTHINFO USER " + server.user);
    if (reply.first == 381)
      reply = Command("AUTHINFO PASS " + server.password);
    if (reply.first != 281)
    {
      Abort();
      const std::string reason =
          "login refused: " + std::to_string(reply.first) + " " + reply.second.substr(0, 60);
      if (IsTooMany(reply.first, reply.second))
        throw NntpTooManyError(reason + " - " + Explain(reply.first, reply.second),
                               reply.first);
      throw NntpAuthError(reason + " - " + Explain(reply.first, reply.second), reply.first);
    }
  }
}

NntpConnection::~NntpConnection()
{
  Abort();
}

void NntpConnection::Abort()
{
  if (closed_.exchange(true))
    return;
  if (transport_)
    transport_->Close();
}

void NntpConnection::Compact()
{
  if (buffer_pos_ == 0)
    return;
  if (buffer_pos_ >= buffer_.size())
  {
    buffer_.clear();
    buffer_pos_ = 0;
    return;
  }
  if (buffer_pos_ >= 64 * 1024 || buffer_pos_ * 2 >= buffer_.size())
  {
    buffer_.erase(0, buffer_pos_);
    buffer_pos_ = 0;
  }
}

void NntpConnection::Fill()
{
  char chunk[kRecvChunk];
  std::string error;
  const int got = transport_->Recv(chunk, sizeof(chunk), error);
  if (got < 0)
    throw NntpError("the connection failed: " + error);
  if (got == 0)
    throw NntpError("the server closed the connection");
  buffer_.append(chunk, static_cast<size_t>(got));
}

std::string NntpConnection::ReadLine()
{
  for (;;)
  {
    const size_t end = buffer_.find("\r\n", buffer_pos_);
    if (end != std::string::npos)
    {
      std::string line = buffer_.substr(buffer_pos_, end - buffer_pos_);
      buffer_pos_ = end + 2;
      Compact();
      return line;
    }
    if (buffer_.size() - buffer_pos_ > kMaxLine)
      throw NntpError("reply line too long");
    Fill();
  }
}

std::pair<int, std::string> NntpConnection::Reply()
{
  const std::string line = ReadLine();
  int code = 0;
  for (int index = 0; index < 3 && index < static_cast<int>(line.size()); ++index)
  {
    if (line[index] < '0' || line[index] > '9')
      break;
    code = code * 10 + (line[index] - '0');
  }
  if (code < 100 || code > 599)
    throw NntpError("bad reply '" + line.substr(0, 40) + "'");
  return {code, line.size() > 4 ? line.substr(4) : std::string()};
}

std::pair<int, std::string> NntpConnection::Command(const std::string& text)
{
  std::string error;
  if (!transport_->SendAll(text.data(), text.size(), error) ||
      !transport_->SendAll("\r\n", 2, error))
    throw NntpError("cannot send: " + error);
  return Reply();
}

NntpBodyResult NntpConnection::ReadBody(BodySink* sink)
{
  NntpBodyResult result;
  auto meta_fn = [&result, sink](const YencMeta& meta)
  {
    result.meta = meta;
    if (sink)
      sink->OnMeta(meta);
  };
  auto data_fn = [&result, sink](const uint8_t* data, size_t size)
  {
    result.bytes += static_cast<int64_t>(size);
    if (sink)
      sink->OnData(data, size);
  };
  YencStreamDecoder decoder(meta_fn, data_fn);
  const auto started = std::chrono::steady_clock::now();
  bool line_start = true;
  auto feed = [&](const char* data, size_t size)
  {
    if (size == 0)
      return;
    const bool has_newline = std::memchr(data, '\n', size) != nullptr;
    if (!line_start && !has_newline)
    {
      decoder.Feed(reinterpret_cast<const uint8_t*>(data), size);
      return;
    }
    if (line_start && data[0] != '.' && !has_newline)
    {
      line_start = false;
      decoder.Feed(reinterpret_cast<const uint8_t*>(data), size);
      return;
    }
    std::string out;
    out.reserve(size);
    for (size_t i = 0; i < size; ++i)
    {
      const char value = data[i];
      if (line_start && value == '.')
      {
        // NNTP dot-stuffing: a doubled leading dot is one real dot.
        line_start = false;
        continue;
      }
      out.push_back(value);
      line_start = value == '\n';
    }
    if (!out.empty())
      decoder.Feed(reinterpret_cast<const uint8_t*>(out.data()), out.size());
  };

  if (buffer_.compare(buffer_pos_, 3, ".\r\n") == 0)
  {
    buffer_pos_ += 3;
    Compact();
  }
  else
  {
    for (;;)
    {
      const size_t found = buffer_.find(kBodyEnd, buffer_pos_);
      if (found != std::string::npos)
      {
        if (found > buffer_pos_)
          feed(buffer_.data() + buffer_pos_, found - buffer_pos_);
        buffer_pos_ = found + 5;
        Compact();
        break;
      }
      const size_t available = buffer_.size() - buffer_pos_;
      if (available > 4)
      {
        const size_t feed_end = buffer_.size() - 4;
        feed(buffer_.data() + buffer_pos_, feed_end - buffer_pos_);
        buffer_pos_ = feed_end;
        Compact();
      }
      Fill();
      const double elapsed =
          std::chrono::duration<double>(std::chrono::steady_clock::now() - started).count();
      if (elapsed > timeout_)
        throw NntpError("timeout reading the article body");
    }
  }

  YencResult decoded = decoder.Finish();
  result.ok = decoded.ok;
  result.crc_ok = decoded.crc_ok;
  result.error = decoded.error;
  if (sink)
    sink->OnDone(result);
  return result;
}

std::vector<NntpBodyResult> NntpConnection::BodyManyStream(
    const std::vector<std::string>& message_ids, const std::vector<BodySink*>& sinks,
    double* first_reply)
{
  std::vector<NntpBodyResult> results;
  results.reserve(message_ids.size());
  if (message_ids.empty())
    return results;

  std::string commands;
  commands.reserve(message_ids.size() * 96);
  for (const std::string& message_id : message_ids)
  {
    commands += "BODY ";
    commands += Angle(message_id);
    commands += "\r\n";
  }
  std::string error;
  if (!transport_->SendAll(commands.data(), commands.size(), error))
    throw NntpError("cannot send BODY: " + error);

  const auto started = std::chrono::steady_clock::now();
  bool first = true;
  for (size_t index = 0; index < message_ids.size(); ++index)
  {
    BodySink* sink = index < sinks.size() ? sinks[index] : nullptr;
    auto reply = Reply();
    if (first)
    {
      first = false;
      if (first_reply)
        *first_reply =
            std::chrono::duration<double>(std::chrono::steady_clock::now() - started).count();
    }
    NntpBodyResult result;
    if (IsMissing(reply.first))
    {
      result.missing = true;
      if (sink)
        sink->OnDone(result);
      results.push_back(std::move(result));
      continue;
    }
    if (reply.first != 222)
      throw NntpError("BODY " + Angle(message_ids[index]) + " answered " +
                          std::to_string(reply.first) + " " + reply.second.substr(0, 60),
                      reply.first);
    result = ReadBody(sink);
    results.push_back(std::move(result));
  }
  return results;
}

}  // namespace engine
