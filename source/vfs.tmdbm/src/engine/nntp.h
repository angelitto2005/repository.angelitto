#pragma once

#include "plan.h"
#include "transport.h"
#include "yenc.h"

#include <atomic>
#include <cstdint>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

namespace engine
{

class NntpError : public std::runtime_error
{
public:
  NntpError(const std::string& message, int code = 0)
    : std::runtime_error(message), code_(code)
  {
  }
  int Code() const { return code_; }

private:
  int code_;
};

class NntpAuthError : public NntpError
{
public:
  using NntpError::NntpError;
};

class NntpTooManyError : public NntpError
{
public:
  using NntpError::NntpError;
};

struct NntpBodyResult
{
  bool missing = false;
  bool ok = false;
  bool crc_ok = true;
  std::string error;
  YencMeta meta;
  int64_t bytes = 0;
};

class BodySink
{
public:
  virtual ~BodySink() = default;
  virtual void OnMeta(const YencMeta& meta) = 0;
  virtual void OnData(const uint8_t* data, size_t size) = 0;
  // Called once per requested article (missing articles included).
  virtual void OnDone(const NntpBodyResult& result) = 0;
};

class NntpConnection
{
public:
  NntpConnection(const ServerConfig& server, int timeout,
                 const std::string& cacert = std::string());
  ~NntpConnection();

  NntpConnection(const NntpConnection&) = delete;
  NntpConnection& operator=(const NntpConnection&) = delete;

  // Pipelined BODY requests; each body is decoded as it arrives and streamed
  // to its sink. Sinks may be null to drain an article without storing it.
  std::vector<NntpBodyResult> BodyManyStream(const std::vector<std::string>& message_ids,
                                             const std::vector<BodySink*>& sinks,
                                             double* first_reply = nullptr);
  const std::string& Greeting() const { return greeting_; }
  void Abort();

private:
  void Fill();
  std::string ReadLine();
  NntpBodyResult ReadBody(BodySink* sink);
  std::pair<int, std::string> Reply();
  std::pair<int, std::string> Command(const std::string& text);
  void Compact();

  std::unique_ptr<Transport> transport_;
  std::string buffer_;
  size_t buffer_pos_ = 0;
  std::string greeting_;
  int timeout_ = 20;
  std::atomic<bool> closed_{false};
};

}  // namespace engine
