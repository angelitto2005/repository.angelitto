# Building the Android libraries

Source: YouROK/TorrServer `MatriX.153`, commit
`1cb8cf2f99a52ced6a88ad7de01e7328634fb23c`.

Build environment used for the hosted libraries:

- Go 1.25.7
- Android NDK r21e (`21.4.7075529`), API 21 toolchains
- Windows x86_64 host

Add `server/mobile/embedded/embedded.go` (copy in this folder) and apply
`settings-close-db.patch` to `server/settings/settings.go`.

From `TorrServer/server` on Windows PowerShell (adjust the NDK and output
paths):

```powershell
$ndk = "<ndk-r21e>\toolchains\llvm\prebuilt\windows-x86_64\bin"
$env:GOOS = "android"; $env:CGO_ENABLED = "1"

# arm64
$env:GOARCH = "arm64"
$env:CC = "$ndk\aarch64-linux-android21-clang.cmd"
$env:CGO_LDFLAGS = "-Wl,-z,max-page-size=16384"
go build -buildmode=c-shared -tags=nosqlite -checklinkname=0 -trimpath -ldflags="-s -w" -o libtorrserver-arm64.so ./server/mobile/embedded

# armv7
$env:GOARCH = "armv7"
$env:CC = "$ndk\armv7a-linux-androideabi21-clang.cmd"
go build -buildmode=c-shared -tags=nosqlite -checklinkname=0 -trimpath -ldflags="-s -w" -o libtorrserver-arm7.so ./server/mobile/embedded
```

The resulting files are the two libraries in the parent folder. Update
`manifest.json` with their SHA-256 hashes and sizes.

SHA-256 of the hosted files (MatriX.153):

- `libtorrserver-arm64.so`:
  `9f757b41b56c0ffd2f41bc7ad7b38225183137de94ae3698cb791ad0feef6f4e`
- `libtorrserver-arm7.so`:
  `6b72fa47a6adac0197eefdcca048bbe8ef66da836a4418db9f64af174cbd89da`
