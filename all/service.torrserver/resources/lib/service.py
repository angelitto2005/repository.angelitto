import subprocess
import os
import stat
import sys
import json
import time
import platform
import urllib.request
import urllib.error
import threading
import base64
import shutil
import hashlib
import xbmc
import xbmcaddon
import xbmcgui

try:
    import ctypes
except Exception:
    ctypes = None

# ==========================
# 1. Detectarea platformei hardware (imbunatatita)
# ==========================
_sys  = platform.system().lower()
_arch = platform.machine().lower()

IS_WINDOWS = _sys == 'windows'
IS_ANDROID = 'ANDROID_STORAGE' in os.environ or os.path.exists('/system/build.prop')

if IS_ANDROID:
    # Metoda 1: uname -m (kernel)
    try:
        uname_m = os.uname().machine.lower()
        if uname_m in ('aarch64', 'arm64', 'armv8l', 'armv8'):
            _arch = 'aarch64'
        elif uname_m in ('armv7l', 'armv7'):
            _arch = 'armv7l'
        else:
            _arch = uname_m
    except Exception:
        pass

    # Metoda 2: ro.product.cpu.abilist
    if _arch not in ('aarch64', 'armv7l', 'x86_64', 'i386'):
        try:
            abi_list = subprocess.check_output(['getprop', 'ro.product.cpu.abilist'], timeout=3).decode().strip().split(',')
            for abi in abi_list:
                if 'arm64' in abi or 'aarch64' in abi:
                    _arch = 'aarch64'
                    break
                elif 'x86_64' in abi:
                    _arch = 'x86_64'
                    break
            else:
                if abi_list:
                    first = abi_list[0]
                    if 'arm' in first:
                        _arch = 'armv7l'
                    elif 'x86' in first:
                        _arch = 'i386'
        except Exception:
            pass

    # Metoda 3: ro.product.cpu.abi (fallback)
    if _arch not in ('aarch64', 'armv7l', 'x86_64', 'i386'):
        try:
            _abi = subprocess.check_output(['getprop', 'ro.product.cpu.abi'], timeout=3).decode().strip().lower()
            if 'arm64' in _abi or 'aarch64' in _abi:
                _arch = 'aarch64'
            elif 'armeabi' in _abi or 'armv7' in _abi:
                _arch = 'armv7l'
            elif 'x86_64' in _abi:
                _arch = 'x86_64'
            else:
                _arch = 'i386'
        except Exception:
            pass

    # Metoda 4: fallback
    if _arch not in ('aarch64', 'armv7l', 'x86_64', 'i386'):
        _arch = platform.machine().lower()
        if _arch.startswith('armv8') or _arch.startswith('aarch64'):
            _arch = 'aarch64'
        elif _arch.startswith('armv7'):
            _arch = 'armv7l'
        elif _arch.startswith('x86_64'):
            _arch = 'x86_64'
        elif _arch.startswith('i686') or _arch.startswith('i386'):
            _arch = 'i386'

    # Bitness-ul procesului Kodi/Python decide ce biblioteca poate fi incarcata.
    # Pe un kernel 64-bit cu Kodi 32-bit (ex: unele Xiaomi) trebuie armv7.
    if _arch in ('aarch64', 'arm64', 'armv8', 'armv8l', 'armv7l', 'armv7', 'armv6l', 'armv5', 'armv5l'):
        _arch = 'aarch64' if sys.maxsize > 2 ** 32 else 'armv7l'
    elif _arch in ('x86_64', 'amd64', 'i386', 'i686'):
        _arch = 'x86_64' if sys.maxsize > 2 ** 32 else 'i386'

    xbmc.log(f"[service.torrserver] Arhitectura detectata: {_arch} (proces {'64' if sys.maxsize > 2 ** 32 else '32'} biti)", xbmc.LOGINFO)
elif _sys == 'linux':
    # Detectare userspace 32-bit pe kernel 64-bit (ex: Vero 4K)
    if _arch in ('aarch64', 'arm64', 'armv8l', 'armv8'):
        try:
            long_bit = subprocess.check_output(['getconf', 'LONG_BIT'], timeout=2).decode().strip()
            if long_bit == '32':
                _arch = 'armv7l'
        except Exception:
            pass
    # Normalizare denumiri arhitectura
    if _arch.startswith('armv8') or _arch.startswith('aarch64'):
        _arch = 'aarch64'
    elif _arch.startswith('armv7'):
        _arch = 'armv7l'
    elif _arch.startswith('armv6'):
        _arch = 'armv6l'
    elif _arch.startswith('armv5'):
        _arch = 'armv5l'
    elif _arch.startswith('x86_64') or _arch == 'amd64':
        _arch = 'x86_64'
    elif _arch.startswith('i686') or _arch.startswith('i386'):
        _arch = 'i386'
    xbmc.log(f"[service.torrserver] Arhitectura detectata: {_arch}", xbmc.LOGINFO)

IS_ARM = _arch in ('aarch64', 'armv8', 'arm64', 'armv8l', 'armv7l', 'armv7', 'armv6l', 'armv5', 'armv5l')

# Mapare arhitectura -> nume binar
_LINUX_ARCH_MAP = {
    'aarch64': 'linux-arm64',
    'arm64': 'linux-arm64',
    'armv8': 'linux-arm64',
    'armv8l': 'linux-arm64',
    'armv7l': 'linux-arm7',
    'armv7': 'linux-arm7',
    'armv6l': 'linux-arm7',
    'armv5': 'linux-arm5',
    'armv5l': 'linux-arm5',
    'x86_64': 'linux-amd64',
    'amd64': 'linux-amd64',
    'i386': 'linux-386',
    'i686': 'linux-386',
}

_ANDROID_ARCH_MAP = {
    'aarch64': 'android-arm64',
    'arm64': 'android-arm64',
    'armv8': 'android-arm64',
    'armv8l': 'android-arm64',
    'armv7l': 'android-arm7',
    'armv7': 'android-arm7',
    'armv6l': 'android-arm7',
    'x86_64': 'android-amd64',
    'amd64': 'android-amd64',
    'i386': 'android-386',
    'i686': 'android-386',
}

# Pe Android biblioteca TorrServer este descarcata din folderul android/ al
# repository-ului si incarcata in procesul Kodi cu ctypes. Nu se descarca
# executabile YouROK si nu se pot rula binare externe (SELinux/namespace).
_ANDROID_LIB_MAP = {
    'aarch64': 'arm64',
    'arm64': 'arm64',
    'armv8': 'arm64',
    'armv8l': 'arm64',
    'armv7l': 'arm7',
    'armv7': 'arm7',
    'armv6l': 'arm7',
    'x86_64': 'x86_64',
    'amd64': 'x86_64',
    'i386': 'x86',
    'i686': 'x86',
}

# Doar aceste biblioteci sunt gazduite in repo (vezi folderul android/).
_ANDROID_FORCE_ARCH_LIBS = {
    'android-arm64': 'libtorrserver-arm64.so',
    'android-arm7': 'libtorrserver-arm7.so',
}

if IS_WINDOWS:
    BIN_NAME = 'TorrServer-windows-amd64.exe'
elif IS_ANDROID:
    BIN_NAME = f'libtorrserver-{_ANDROID_LIB_MAP.get(_arch, "arm64")}.so'
else:
    BIN_NAME = f'TorrServer-{_LINUX_ARCH_MAP.get(_arch, "linux-arm64")}'

# ==========================
# 2. Initializare addon
# ==========================
_addon     = xbmcaddon.Addon()
ADDON_ID   = _addon.getAddonInfo('id')
ADDON_PATH = _addon.getAddonInfo('path')

if IS_WINDOWS:
    _exe_dir  = os.path.dirname(sys.executable)
    _portable = os.path.join(_exe_dir, 'portable_data')
    _kodi_base = _portable if os.path.exists(_portable) else os.path.join(os.environ.get('APPDATA', ''), 'Kodi')
elif IS_ANDROID:
    possible_paths = [
        '/data/data/org.xbmc.kodi/files/.kodi',
        '/storage/emulated/0/Android/data/org.xbmc.kodi/files/.kodi',
        '/sdcard/Android/data/org.xbmc.kodi/files/.kodi'
    ]
    _kodi_base = None
    for p in possible_paths:
        if os.path.exists(p):
            _kodi_base = p
            break
    if _kodi_base is None:
        _kodi_base = possible_paths[0]
    xbmc.log(f"[{ADDON_ID}] Kodi base path: {_kodi_base}", xbmc.LOGINFO)
elif os.path.exists('/storage/.kodi'):
    _kodi_base = '/storage/.kodi'
else:
    _kodi_base = os.path.join(os.path.expanduser('~'), '.kodi')

ADDON_DATA = os.path.join(_kodi_base, 'userdata', 'addon_data', ADDON_ID)

if IS_ANDROID:
    TORRSERVER_PATH = os.path.join(ADDON_DATA, 'bin', BIN_NAME)
else:
    TORRSERVER_PATH = os.path.join(ADDON_PATH, 'resources', 'bin', BIN_NAME)

PID_FILE        = os.path.join(ADDON_DATA, 'torrserver.pid')
GITHUB_API      = 'https://api.github.com/repos/YouROK/TorrServer/releases/latest'
GITHUB_RELEASES = 'https://api.github.com/repos/YouROK/TorrServer/releases?per_page=10'
GITHUB_DOWNLOAD = 'https://github.com/YouROK/TorrServer/releases/latest/download/'

# Android: biblioteca (libtorrserver-arm64.so / libtorrserver-arm7.so) este
# gazduita in folderul android/ din repository-ul acestui addon, nu la YouROK.
# Fisierele au nume fixe, deci o compilare noua se pune pur si simplu peste
# ele; manifest.json contine SHA-256 si versiunea pentru verificare.
ANDROID_LIBS_BASE = 'https://raw.githubusercontent.com/angelitto2005/repository.angelitto/main/android/'
ANDROID_MANIFEST_URL = ANDROID_LIBS_BASE + 'manifest.json'
USER_AGENT = 'Kodi-TorrServer-Addon'

STRINGS_EN = os.path.join(ADDON_PATH, 'resources', 'language', 'resource.language.en_gb', 'strings.po')
STRINGS_RO = os.path.join(ADDON_PATH, 'resources', 'language', 'resource.language.ro_ro', 'strings.po')

# Toate notificarile folosesc aceeasi iconita ca addonul (icon.png).
NOTIFICATION_ICON = os.path.join(ADDON_PATH, 'icon.png')
# Numele addonului, colorat ca in addon.xml: Torr portocaliu, Server gri.
NOTIFICATION_HEADING = '[B][COLOR orange]Torr[COLOR gray]Server[/COLOR][/B]'


def notify(message, duration=4000):
    xbmcgui.Dialog().notification(NOTIFICATION_HEADING, message, NOTIFICATION_ICON, duration, False)

xbmc.log(f"[{ADDON_ID}] Platforma: {_sys}/{_arch} | Android={IS_ANDROID} | Binar: {BIN_NAME}", xbmc.LOGINFO)
xbmc.log(f"[{ADDON_ID}] ADDON_DATA: {ADDON_DATA}", xbmc.LOGINFO)
xbmc.log(f"[{ADDON_ID}] TORRSERVER_PATH: {TORRSERVER_PATH}", xbmc.LOGINFO)


def s2i(val, default=0):
    try:
        return int(val) if val else default
    except (ValueError, TypeError):
        return default


def get_local_version(port):
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/echo", method="GET")
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.read().decode().strip()
    except Exception:
        return None


def get_latest_version():
    try:
        req = urllib.request.Request(GITHUB_API)
        req.add_header('User-Agent', 'Kodi-TorrServer-Addon')
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode())
            return data.get('tag_name', '').strip()
    except Exception as e:
        xbmc.log(f"[{ADDON_ID}] Eroare GitHub API: {str(e)}", xbmc.LOGERROR)
        return None


class TorrServerService(xbmc.Monitor):
    def __init__(self):
        xbmc.Monitor.__init__(self)
        self.process = None
        self._android_lib = None
        self._ignore_settings_change = 0
        self._last_installed_version_text = _addon.getSetting('installed_version')
        self.available_versions = []
        self.available_urls = []
        self.read_settings()
        xbmc.log(f"[{ADDON_ID}] Service pornit", xbmc.LOGINFO)
        if IS_ANDROID:
            xbmc.log(f"[{ADDON_ID}] Android: biblioteca TorrServer este descarcata din repository-ul addonului; versiunile YouROK nu se folosesc", xbmc.LOGINFO)
        else:
            threading.Thread(target=self._load_versions, daemon=True).start()

    def _load_versions(self):
        try:
            req = urllib.request.Request(GITHUB_RELEASES)
            req.add_header('User-Agent', 'Kodi-TorrServer-Addon')
            with urllib.request.urlopen(req, timeout=10) as r:
                releases = json.loads(r.read().decode())
            self.available_versions = []
            self.available_urls = []
            bin_name = self._get_bin_name()
            for rel in releases:
                tag = rel.get('tag_name', '')
                for asset in rel.get('assets', []):
                    if asset.get('name', '') == bin_name:
                        self.available_versions.append(tag)
                        self.available_urls.append(asset.get('browser_download_url', ''))
                        break
            xbmc.log(f"[{ADDON_ID}] Versiuni disponibile: {self.available_versions}", xbmc.LOGINFO)
        except Exception as e:
            xbmc.log(f"[{ADDON_ID}] Eroare incarcare versiuni: {str(e)}", xbmc.LOGERROR)

    def read_settings(self):
        a = _addon
        self.port                 = s2i(a.getSetting('torrserver_port'), 8090)
        self.download_path        = a.getSetting('download_path')
        self.disconnect_timeout   = s2i(a.getSetting('torrent_disconnect_timeout'), 30)
        self.responsive_mode      = a.getSetting('responsive_mode') == 'true'
        self.remove_cache_on_drop = a.getSetting('remove_cache_on_drop') == 'true'
        self.enable_debug         = a.getSetting('enable_debug') == 'true'
        cache_mb                  = s2i(a.getSetting('cache_size'), 64)
        self.cache_size           = cache_mb * 1024 * 1024
        self.use_ram              = a.getSetting('use_ram') == 'true'
        self.reader_read_ahead    = s2i(a.getSetting('reader_read_ahead'), 95)
        self.preload_cache        = s2i(a.getSetting('preload_cache'), 50)
        self.retrackers_mode      = s2i(a.getSetting('retrackers_mode'), 1)
        self.force_encrypt        = a.getSetting('force_encrypt') == 'true'
        self.enable_dht           = a.getSetting('enable_dht') == 'true'
        self.enable_upnp          = a.getSetting('enable_upnp') == 'true'
        self.disable_pex          = a.getSetting('disable_pex') == 'true'
        self.disable_tcp          = a.getSetting('disable_tcp') == 'true'
        self.disable_utp          = a.getSetting('disable_utp') == 'true'
        self.disable_upload       = a.getSetting('disable_upload') == 'true'
        self.enable_ipv6          = a.getSetting('enable_ipv6') == 'true'
        self.connections_limit    = s2i(a.getSetting('connections_limit'), 25)
        self.peers_listen_port    = s2i(a.getSetting('peers_listen_port'), 0)
        self.download_rate        = s2i(a.getSetting('download_rate'), 0)
        self.upload_rate          = s2i(a.getSetting('upload_rate'), 0)
        self.enable_dlna          = a.getSetting('enable_dlna') == 'true'
        self.friendly_name        = a.getSetting('friendly_name') or 'TorrServer'
        self.enable_auth          = a.getSetting('enable_auth') == 'true'
        self.username             = a.getSetting('username')
        self.password             = a.getSetting('password')
        self.auto_update          = a.getSetting('auto_update') == 'true'
        self.show_version_on_start = a.getSetting('show_version_on_start') == 'true'
        self.notify_update_on_start = a.getSetting('notify_update_on_start') == 'true'
        self.force_arch           = a.getSetting('force_arch')
        self.auto_cleanup_hours   = s2i(a.getSetting('auto_cleanup_hours'), 0)
        xbmc.log(f"[{ADDON_ID}] Setari: Port={self.port} Cache={cache_mb}MB RAM={self.use_ram} DHT={self.enable_dht} UPnP={self.enable_upnp}", xbmc.LOGINFO)
        xbmc.log(f"[{ADDON_ID}] Arhitectura detectata: {_arch} | Force arch: {self.force_arch} | Binar: {self._get_bin_name()}", xbmc.LOGINFO)

    def _get_bin_name(self):
        if IS_ANDROID:
            # Pe Android se folosesc doar bibliotecile noastre, nu binare YouROK.
            if self.force_arch and self.force_arch in _ANDROID_FORCE_ARCH_LIBS:
                # Un proces Kodi de 32-bit nu poate incarca arm64 si invers.
                process_64 = sys.maxsize > 2 ** 32
                forced_64 = self.force_arch == 'android-arm64'
                if forced_64 == process_64:
                    return _ANDROID_FORCE_ARCH_LIBS[self.force_arch]
                xbmc.log(f"[{ADDON_ID}] Force arch {self.force_arch} este incompatibil cu procesul Kodi {'64' if process_64 else '32'}-bit; folosesc {BIN_NAME}", xbmc.LOGWARNING)
            return BIN_NAME
        if self.force_arch and self.force_arch != 'auto':
            suffix = self.force_arch
            if IS_WINDOWS and not suffix.endswith('.exe'):
                suffix += '.exe'
            return f'TorrServer-{suffix}'
        return BIN_NAME

    def _get_binary_path(self):
        name = self._get_bin_name()
        if IS_ANDROID:
            return os.path.join(ADDON_DATA, 'bin', name)
        return os.path.join(ADDON_PATH, 'resources', 'bin', name)

    # ==========================
    # Android: descarcare din repo + incarcare ctypes
    # ==========================
    def _fetch_android_manifest(self):
        req = urllib.request.Request(ANDROID_MANIFEST_URL)
        req.add_header('User-Agent', USER_AGENT)
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode('utf-8'))

    def _android_manifest_entry(self, bin_name):
        data = self._fetch_android_manifest()
        libs = data.get('libraries') or {}
        entry = libs.get(bin_name)
        if not entry:
            raise RuntimeError(f'{bin_name} nu apare in manifestul Android')
        return data, entry

    def _file_sha256(self, path):
        digest = hashlib.sha256()
        with open(path, 'rb') as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b''):
                digest.update(chunk)
        return digest.hexdigest().lower()

    def _sync_android_library(self, force=False):
        """Descarca biblioteca potrivita din repo daca lipseste sau se schimba."""
        bin_name = self._get_bin_name()
        bin_path = self._get_binary_path()
        try:
            manifest, entry = self._android_manifest_entry(bin_name)
        except Exception as e:
            xbmc.log(f"[{ADDON_ID}] Manifest Android indisponibil: {e}", xbmc.LOGERROR)
            # Ca si pe desktop, o biblioteca deja instalata permite pornirea
            # si fara retea. Nu se descarca nimic in acest caz; la urmatoarea
            # pornire cu retea se verifica din nou SHA-256 fata de manifest.
            if not force and os.path.exists(bin_path) and os.path.getsize(bin_path) > 0:
                xbmc.log(f"[{ADDON_ID}] Folosesc biblioteca Android existenta fara verificare: {bin_path}", xbmc.LOGWARNING)
                return True
            return False
        expected = str(entry.get('sha256', '')).lower()
        version = entry.get('version') or manifest.get('version') or 'unknown'
        if not expected or len(expected) != 64:
            xbmc.log(f"[{ADDON_ID}] Manifest Android invalid pentru {bin_name}: sha256 lipsa", xbmc.LOGERROR)
            return False
        if os.path.exists(bin_path) and not force:
            try:
                actual = self._file_sha256(bin_path)
                if actual == expected:
                    xbmc.log(f"[{ADDON_ID}] Biblioteca Android este la zi: {bin_name} ({version})", xbmc.LOGINFO)
                    return True
                xbmc.log(f"[{ADDON_ID}] Biblioteca Android difera de manifest (local {actual[:12]} vs {expected[:12]}); o actualizez", xbmc.LOGWARNING)
            except Exception as e:
                xbmc.log(f"[{ADDON_ID}] Nu pot verifica biblioteca Android existenta: {e}", xbmc.LOGWARNING)
        log_ver = version
        xbmc.log(f"[{ADDON_ID}] Descarc biblioteca Android {bin_name} ({log_ver}) din repo", xbmc.LOGINFO)
        notify(f'Downloading Android library {bin_name}...', 8000)
        tmp_path = bin_path + '.tmp'
        try:
            os.makedirs(os.path.dirname(bin_path), exist_ok=True)
            url = ANDROID_LIBS_BASE + bin_name
            req = urllib.request.Request(url)
            req.add_header('User-Agent', USER_AGENT)
            with urllib.request.urlopen(req, timeout=30) as r, open(tmp_path, 'wb') as f:
                shutil.copyfileobj(r, f, 1024 * 1024)
            actual = self._file_sha256(tmp_path)
            if actual != expected:
                raise RuntimeError(f'SHA-256 nu corespunde: asteptat {expected}, primit {actual}')
            if os.path.exists(bin_path):
                shutil.copy2(bin_path, bin_path + '.bak')
            os.replace(tmp_path, bin_path)
            try:
                os.chmod(bin_path, 0o755)
            except OSError:
                pass
            xbmc.log(f"[{ADDON_ID}] Biblioteca Android descarcata si verificata: {bin_path} ({bin_name}, {version})", xbmc.LOGINFO)
            notify(f'Android library downloaded successfully ({version})', 5000)
            return True
        except Exception as e:
            xbmc.log(f"[{ADDON_ID}] Descarcarea bibliotecii Android a esuat: {e}", xbmc.LOGERROR)
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            notify('Android library download failed', 5000)
            return False

    def _get_android_alt_bin_dirs(self):
        # Pe Android, linkerul permite dlopen doar din directorul privat al
        # aplicatiei. Kodi foloseste special://xbmcaltbinaddons/ pentru
        # bibliotecile addonurilor binare; folderul addonului de pe
        # /storage/emulated/0 este blocat de namespace-ul clns-4.
        candidates = []
        modules = []
        try:
            import xbmcvfs
            modules.append(xbmcvfs)
        except Exception:
            pass
        modules.append(xbmc)
        for module in modules:
            try:
                translate = getattr(module, 'translatePath', None)
                if not callable(translate):
                    continue
                path = translate('special://xbmcaltbinaddons/')
                if path and os.path.isabs(path):
                    candidates.append(path)
            except Exception as e:
                xbmc.log(f"[{ADDON_ID}] Nu pot traduce special://xbmcaltbinaddons/: {e}", xbmc.LOGDEBUG)
        env_path = os.environ.get('KODI_BINADDON_PATH')
        if env_path and os.path.isabs(env_path):
            candidates.append(env_path)
        result = []
        for path in candidates:
            path = os.path.normpath(path)
            if path not in result:
                result.append(path)
        return result

    def _cache_android_library(self, source_path):
        # Copiem biblioteca in cache-ul intern inainte de dlopen, exact ca
        # loaderul de addonuri binare Kodi (CAddonDll::GetDllPath pe Android).
        name = os.path.basename(source_path)
        src_stat = os.stat(source_path)
        errors = []
        for alt_dir in self._get_android_alt_bin_dirs():
            dst_path = os.path.join(alt_dir, name)
            try:
                if os.path.abspath(dst_path) == os.path.abspath(source_path):
                    return dst_path
                os.makedirs(alt_dir, exist_ok=True)
                needs_copy = True
                try:
                    dst_stat = os.stat(dst_path)
                    if dst_stat.st_size == src_stat.st_size and dst_stat.st_mtime >= src_stat.st_mtime:
                        needs_copy = False
                except OSError:
                    pass
                if needs_copy:
                    tmp_path = f"{dst_path}.{os.getpid()}.tmp"
                    xbmc.log(f"[{ADDON_ID}] Copiez biblioteca Android in cache Kodi: {dst_path}", xbmc.LOGINFO)
                    try:
                        shutil.copyfile(source_path, tmp_path)
                        try:
                            os.chmod(tmp_path, 0o755)
                        except OSError:
                            pass
                        os.replace(tmp_path, dst_path)
                    finally:
                        if os.path.exists(tmp_path):
                            try:
                                os.remove(tmp_path)
                            except OSError:
                                pass
                else:
                    xbmc.log(f"[{ADDON_ID}] Biblioteca Android este deja in cache: {dst_path}", xbmc.LOGINFO)
                return dst_path
            except Exception as e:
                errors.append(f"{alt_dir}: {e}")
                xbmc.log(f"[{ADDON_ID}] Nu pot copia biblioteca Android in {alt_dir}: {e}", xbmc.LOGWARNING)
        if errors:
            xbmc.log(f"[{ADDON_ID}] Cache biblioteca Android indisponibil: {'; '.join(errors)}", xbmc.LOGWARNING)
        return source_path

    def _load_android_library(self):
        if self._android_lib is not None:
            return self._android_lib
        if ctypes is None:
            raise RuntimeError("modulul Python ctypes nu este disponibil")
        lib_path = self._get_binary_path()
        if not os.path.exists(lib_path):
            raise RuntimeError(f"biblioteca Android lipseste: {lib_path}")
        load_path = self._cache_android_library(lib_path)
        xbmc.log(f"[{ADDON_ID}] Incarc biblioteca Android din: {load_path}", xbmc.LOGINFO)
        try:
            lib = ctypes.CDLL(load_path)
        except OSError as e:
            xbmc.log(f"[{ADDON_ID}] dlopen a esuat pentru {load_path}: {e}", xbmc.LOGERROR)
            raise
        lib.torrserver_start.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        lib.torrserver_start.restype = ctypes.c_void_p
        lib.torrserver_stop.argtypes = []
        lib.torrserver_stop.restype = ctypes.c_void_p
        lib.torrserver_is_running.argtypes = []
        lib.torrserver_is_running.restype = ctypes.c_int
        lib.torrserver_version.argtypes = []
        lib.torrserver_version.restype = ctypes.c_void_p
        lib.torrserver_free_string.argtypes = [ctypes.c_void_p]
        lib.torrserver_free_string.restype = None
        self._android_lib = lib
        return lib

    def _android_native_message(self, lib, ptr):
        if not ptr:
            return ''
        try:
            return ctypes.string_at(ptr).decode('utf-8', 'replace')
        finally:
            lib.torrserver_free_string(ptr)

    def _start_android_torrserver(self):
        try:
            lib = self._load_android_library()
            http_auth = 1 if (self.enable_auth and self.username and self.password) else 0
            message = self._android_native_message(
                lib,
                lib.torrserver_start(int(self.port), ADDON_DATA.encode('utf-8'), http_auth)
            )
            if message and message != 'server is already running':
                xbmc.log(f"[{ADDON_ID}] Pornire TorrServer incorporat esuata: {message}", xbmc.LOGERROR)
                notify('Server start failed', 4000)
                return False
            version = self._android_native_message(lib, lib.torrserver_version())
            xbmc.log(f"[{ADDON_ID}] TorrServer incorporat pornit: {self._get_bin_name()} | motor={version} | Port={self.port} | Auth={bool(http_auth)}", xbmc.LOGINFO)
            if self.wait_for_server(timeout=20):
                self._update_version_setting()
                if not self.apply_settings_via_api():
                    xbmc.log(f"[{ADDON_ID}] Setarile API au esuat", xbmc.LOGWARNING)
                return True
            xbmc.log(f"[{ADDON_ID}] Serverul incorporat nu a raspuns in timp util", xbmc.LOGERROR)
            notify('Server did not start', 4000)
            return False
        except Exception as e:
            xbmc.log(f"[{ADDON_ID}] Eroare la pornirea bibliotecii Android: {e}", xbmc.LOGERROR)
            notify('Android library could not be loaded', 5000)
            return False

    def _stop_android_torrserver(self):
        lib = self._android_lib
        if lib is None:
            return
        try:
            message = self._android_native_message(lib, lib.torrserver_stop())
            if message:
                xbmc.log(f"[{ADDON_ID}] Oprire TorrServer incorporat: {message}", xbmc.LOGWARNING)
            else:
                xbmc.log(f"[{ADDON_ID}] TorrServer incorporat oprit", xbmc.LOGINFO)
        except Exception as e:
            xbmc.log(f"[{ADDON_ID}] Eroare la oprirea bibliotecii Android: {e}", xbmc.LOGWARNING)

    def _platform_name(self):
        if IS_ANDROID:
            return 'Android'
        if IS_WINDOWS:
            return 'Windows'
        if _sys == 'darwin':
            return 'macOS'
        return 'Linux'

    def _binary_arch(self):
        name = os.path.basename(self._get_bin_name())
        stem = os.path.splitext(name)[0]
        for token in reversed(stem.split('-')):
            if token in ('amd64', 'x86_64', 'arm64', 'arm7', 'arm5', '386', 'x86'):
                return token
        return stem

    def _write_installed_version(self, version):
        if not version:
            return
        text = f"{version} | {self._platform_name()} | {self._binary_arch()}"
        a = _addon
        if a.getSetting('installed_version') == text:
            self._last_installed_version_text = text
            return
        self._last_installed_version_text = text
        self._ignore_settings_change += 1
        a.setSetting('installed_version', text)
        xbmc.log(f"[{ADDON_ID}] Versiune instalata afisata: {text}", xbmc.LOGINFO)

    def _update_version_setting(self):
        def _worker():
            try:
                ver = get_local_version(self.port)
                if ver:
                    self._write_installed_version(ver)
                if self.show_version_on_start:
                    if not ver:
                        time.sleep(2)
                        ver = get_local_version(self.port)
                        if ver:
                            self._write_installed_version(ver)
                    else:
                        time.sleep(2)
                    notify(f'Running version: {ver or "unknown"}', 3000)
            except Exception:
                pass
        threading.Thread(target=_worker, daemon=True).start()

    def _auth_header(self):
        if self.enable_auth and self.username and self.password:
            token = base64.b64encode(f"{self.username}:{self.password}".encode()).decode()
            return {"Authorization": f"Basic {token}"}
        return {}

    def _post(self, payload, timeout=5):
        data = json.dumps(payload).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/settings", data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        for k, v in self._auth_header().items():
            req.add_header(k, v)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode()

    def _torrents_request(self, payload=None, timeout=5):
        if payload:
            data = json.dumps(payload).encode()
            req = urllib.request.Request(f"http://127.0.0.1:{self.port}/torrents", data=data, method="POST")
            req.add_header("Content-Type", "application/json")
        else:
            req = urllib.request.Request(f"http://127.0.0.1:{self.port}/torrents", method="GET")
        for k, v in self._auth_header().items():
            req.add_header(k, v)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())

    def _cleanup_old_torrents(self):
        hours = self.auto_cleanup_hours
        if hours <= 0:
            return
        try:
            torrents = self._torrents_request()
            if not isinstance(torrents, list):
                return
            now = time.time()
            cutoff = now - hours * 3600
            removed = 0
            for t in torrents:
                t_hash = t.get('hash', '')
                if not t_hash:
                    continue
                state = t.get('state', 0)
                stop_date = t.get('stop_date', 0)
                if state >= 2 and stop_date > 0 and stop_date < cutoff:
                    self._torrents_request({"action": "remove", "hash": t_hash}, timeout=5)
                    xbmc.log(f"[{ADDON_ID}] Cleanup: eliminat torrent {t.get('title', t_hash)} (oprit de {int((now-stop_date)/3600)}h)", xbmc.LOGINFO)
                    removed += 1
            if removed:
                xbmc.log(f"[{ADDON_ID}] Cleanup: {removed} torente eliminate", xbmc.LOGINFO)
        except Exception as e:
            xbmc.log(f"[{ADDON_ID}] Cleanup error: {str(e)}", xbmc.LOGDEBUG)

    def wait_for_server(self, timeout=20):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{self.port}/echo", method="GET")
                for k, v in self._auth_header().items():
                    req.add_header(k, v)
                with urllib.request.urlopen(req, timeout=3) as r:
                    r.read()
                xbmc.log(f"[{ADDON_ID}] Serverul este gata", xbmc.LOGINFO)
                return True
            except BaseException:
                time.sleep(1)
        xbmc.log(f"[{ADDON_ID}] Serverul nu a raspuns in {timeout}s", xbmc.LOGERROR)
        return False

    def apply_settings_via_api(self):
        try:
            raw = self._post({"action": "get"})
            current = json.loads(raw)
            current["CacheSize"]                = self.cache_size
            current["UseDisk"]                  = not self.use_ram
            current["ReaderReadAHead"]          = self.reader_read_ahead
            current["PreloadCache"]             = self.preload_cache
            current["RemoveCacheOnDrop"]        = self.remove_cache_on_drop
            current["ForceEncrypt"]             = self.force_encrypt
            current["RetrackersMode"]           = self.retrackers_mode
            current["TorrentDisconnectTimeout"] = self.disconnect_timeout
            current["EnableDebug"]              = self.enable_debug
            current["ResponsiveMode"]           = self.responsive_mode
            current["EnableDLNA"]               = self.enable_dlna
            current["FriendlyName"]             = self.friendly_name
            current["EnableIPv6"]               = self.enable_ipv6
            current["DisableTCP"]               = self.disable_tcp
            current["DisableUTP"]               = self.disable_utp
            current["DisableUPNP"]              = not self.enable_upnp
            current["DisableDHT"]               = not self.enable_dht
            current["DisablePEX"]               = self.disable_pex
            current["DisableUpload"]            = self.disable_upload
            current["DownloadRateLimit"]        = self.download_rate
            current["UploadRateLimit"]          = self.upload_rate
            current["ConnectionsLimit"]         = self.connections_limit
            current["PeersListenPort"]          = self.peers_listen_port
            if self.download_path:
                current["TorrentsSavePath"] = self.download_path
            self._post({"action": "set", "sets": current})
            xbmc.log(f"[{ADDON_ID}] Setari aplicate prin API cu succes", xbmc.LOGINFO)
            return True
        except BaseException as e:
            xbmc.log(f"[{ADDON_ID}] Eroare aplicare setari API: {str(e)}", xbmc.LOGERROR)
            return False

    def download_binary(self, notify_success=True):
        if IS_ANDROID:
            return self._sync_android_library(force=True)
        bin_name = self._get_bin_name()
        bin_path = self._get_binary_path()
        xbmc.log(f"[{ADDON_ID}] Descarcare {bin_name} ...", xbmc.LOGINFO)
        notify(f'Downloading {bin_name}, please wait...', 10000)
        try:
            url = f"{GITHUB_DOWNLOAD}{bin_name}"
            os.makedirs(os.path.dirname(bin_path), exist_ok=True)
            tmp_path = bin_path + '.tmp'
            bak_path = bin_path + '.bak'
            xbmc.log(f"[{ADDON_ID}] Download din: {url}", xbmc.LOGINFO)
            urllib.request.urlretrieve(url, tmp_path)
            if os.path.exists(bin_path):
                shutil.copy2(bin_path, bak_path)
                xbmc.log(f"[{ADDON_ID}] Backup salvat: {bak_path}", xbmc.LOGINFO)
                os.remove(bin_path)
            os.rename(tmp_path, bin_path)
            xbmc.log(f"[{ADDON_ID}] Descarcare completa: {bin_path}", xbmc.LOGINFO)
            if notify_success:
                notify(f'Downloaded {bin_name} successfully', 5000)
            return True
        except Exception as e:
            xbmc.log(f"[{ADDON_ID}] Eroare la descarcare: {str(e)}", xbmc.LOGERROR)
            tmp_path = self._get_binary_path() + '.tmp'
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            return False

    def ensure_executable(self):
        bin_path = self._get_binary_path()
        if IS_ANDROID:
            # Versiunea curenta a bibliotecii se sincronizeaza automat din repo:
            # daca lipseste sau SHA-256 difera, se descarca inainte de dlopen.
            if not self._sync_android_library():
                xbmc.log(f"[{ADDON_ID}] Biblioteca Android nu este disponibila", xbmc.LOGERROR)
                return False
            xbmc.log(f"[{ADDON_ID}] Biblioteca Android disponibila: {bin_path}", xbmc.LOGINFO)
            return True
        if not os.path.exists(bin_path):
            if not self.download_binary():
                xbmc.log(f"[{ADDON_ID}] Binarul nu e disponibil, abort", xbmc.LOGERROR)
                return False

        if not IS_WINDOWS:
            try:
                os.chmod(bin_path, 0o755)
                xbmc.log(f"[{ADDON_ID}] Permisiuni setate la 0755", xbmc.LOGINFO)
            except Exception as e:
                xbmc.log(f"[{ADDON_ID}] chmod error: {e}", xbmc.LOGERROR)

        if not os.access(bin_path, os.X_OK):
            xbmc.log(f"[{ADDON_ID}] Fisierul NU este executabil dupa chmod! Sistemul restrictioneaza executia.", xbmc.LOGERROR)
            return False
        else:
            xbmc.log(f"[{ADDON_ID}] Fisierul este executabil", xbmc.LOGINFO)

        return True

    def _check_update_on_start(self):
        if IS_ANDROID:
            xbmc.log(f"[{ADDON_ID}] Android: biblioteca TorrServer se sincronizeaza automat din repo la pornire", xbmc.LOGINFO)
            return
        if not self.auto_update and not self.notify_update_on_start:
            xbmc.log(f"[{ADDON_ID}] Auto-update si notify dezactivate, skip", xbmc.LOGINFO)
            return
        time.sleep(5)
        try:
            local_ver = get_local_version(self.port)
            if not local_ver:
                return
            latest_ver = get_latest_version()
            if not latest_ver:
                return
            if local_ver == latest_ver:
                xbmc.log(f"[{ADDON_ID}] TorrServer este la zi: {local_ver}", xbmc.LOGINFO)
                return
            xbmc.log(f"[{ADDON_ID}] Update disponibil: {local_ver} -> {latest_ver}", xbmc.LOGINFO)
            if self.auto_update:
                confirmed = xbmcgui.Dialog().yesno("TorrServer Update", f"New version available. Current: {local_ver}. New: {latest_ver}. Download and install now?")
                if not confirmed:
                    return
                xbmc.log(f"[{ADDON_ID}] Auto-update: instalez {latest_ver}...", xbmc.LOGINFO)
                self.stop_torrserver()
                time.sleep(1)
                if self.download_binary(notify_success=False):
                    if not IS_WINDOWS:
                        try:
                            os.chmod(self._get_binary_path(), 0o755)
                        except Exception:
                            pass
                    self.start_torrserver()
                    notify(f'Updated to {latest_ver}!', 4000)
                else:
                    xbmc.log(f"[{ADDON_ID}] Auto-update download esuat", xbmc.LOGERROR)
                    self.start_torrserver()
            elif self.notify_update_on_start:
                notify(f'New version available: {latest_ver}', 5000)
        except Exception as e:
            xbmc.log(f"[{ADDON_ID}] Eroare check update la pornire: {str(e)}", xbmc.LOGERROR)

    def check_and_update_binary(self):
        if IS_ANDROID:
            xbmc.log(f"[{ADDON_ID}] Android: actualizarea binarului YouROK nu se aplica", xbmc.LOGINFO)
            return
        xbmc.log(f"[{ADDON_ID}] Verificare update binar...", xbmc.LOGINFO)
        local_ver = get_local_version(self.port)
        if not local_ver:
            notify('Server not responding. Start the service first.', 4000)
            return
        latest_ver = get_latest_version()
        if not latest_ver:
            notify('Could not check version. Check internet connection.', 4000)
            return
        xbmc.log(f"[{ADDON_ID}] Versiune locala: {local_ver} | Ultima versiune: {latest_ver}", xbmc.LOGINFO)
        if local_ver == latest_ver:
            notify(f'Up to date! Version {local_ver} is the latest.', 4000)
            return
        confirmed = xbmcgui.Dialog().yesno('TorrServer Update', f'New version available!\n\nCurrent: {local_ver}\nNew: {latest_ver}\n\nDownload and install now?')
        if not confirmed:
            xbmc.log(f"[{ADDON_ID}] Update anulat de utilizator", xbmc.LOGINFO)
            return
        notify(f'Downloading {latest_ver}...', 3000)
        self.stop_torrserver()
        time.sleep(1)
        if self.download_binary(notify_success=False):
            if not IS_WINDOWS:
                try:
                    os.chmod(self._get_binary_path(), 0o755)
                except Exception as e:
                    xbmc.log(f"[{ADDON_ID}] chmod error: {e}", xbmc.LOGERROR)
            self.start_torrserver()
            notify(f'Updated to {latest_ver} successfully!', 4000)
        else:
            notify('Download failed. Please try again.', 4000)
            self.start_torrserver()

    def show_version_dialog(self):
        if IS_ANDROID:
            xbmc.log(f"[{ADDON_ID}] Android: lista de versiuni YouROK nu se foloseste", xbmc.LOGINFO)
            return
        if not self.available_versions:
            notify('Version list not loaded yet. Try again in a moment.', 4000)
            return
        local_ver = get_local_version(self.port)
        items = []
        for i, ver in enumerate(self.available_versions):
            label = f'{ver} (installed)' if ver == local_ver else ver
            items.append(label)
        idx = xbmcgui.Dialog().select('TorrServer - Select version to install', items)
        if idx < 0:
            return
        self.install_version(idx)

    def install_version(self, idx):
        if IS_ANDROID:
            xbmc.log(f"[{ADDON_ID}] Android: instalarea versiunilor YouROK nu se aplica", xbmc.LOGINFO)
            return
        if idx >= len(self.available_versions):
            return
        chosen_tag = self.available_versions[idx]
        chosen_url = self.available_urls[idx]
        confirmed = xbmcgui.Dialog().yesno('TorrServer', f'Install version {chosen_tag}?')
        if not confirmed:
            return
        notify(f'Downloading {chosen_tag}...', 3000)
        self.stop_torrserver()
        time.sleep(1)
        bin_path = self._get_binary_path()
        bak_path = bin_path + '.bak'
        tmp_path = bin_path + '.tmp'
        try:
            urllib.request.urlretrieve(chosen_url, tmp_path)
            if os.path.exists(bin_path):
                shutil.copy2(bin_path, bak_path)
                xbmc.log(f"[{ADDON_ID}] Backup salvat: {bak_path}", xbmc.LOGINFO)
                os.remove(bin_path)
            os.rename(tmp_path, bin_path)
            if not IS_WINDOWS:
                try:
                    os.chmod(bin_path, 0o755)
                except Exception as e:
                    xbmc.log(f"[{ADDON_ID}] chmod error: {e}", xbmc.LOGERROR)
            ver_file = os.path.join(ADDON_DATA, 'current_version.txt')
            with open(ver_file, 'w') as vf:
                vf.write(chosen_tag)
            xbmc.log(f"[{ADDON_ID}] Versiune instalata: {chosen_tag}", xbmc.LOGINFO)
            if self.auto_update:
                self._ignore_settings_change += 1
                xbmcaddon.Addon(ADDON_ID).setSetting('auto_update', 'false')
                self.auto_update = False
                xbmc.log(f"[{ADDON_ID}] Auto-update dezactivat dupa instalare manuala", xbmc.LOGINFO)
            self.start_torrserver()
            notify(f'Installed {chosen_tag} successfully! Auto-update disabled.', 4000)
        except Exception as e:
            xbmc.log(f"[{ADDON_ID}] Eroare download install_version: {str(e)}", xbmc.LOGERROR)
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            notify('Download failed.', 4000)
            self.start_torrserver()

    def rollback(self):
        if IS_ANDROID:
            xbmc.log(f"[{ADDON_ID}] Android: rollback-ul binarului YouROK nu se aplica", xbmc.LOGINFO)
            return
        bak_path = self._get_binary_path() + '.bak'
        if not os.path.exists(bak_path):
            notify('No backup found for rollback.', 4000)
            return
        confirmed = xbmcgui.Dialog().yesno('TorrServer Rollback', 'Restore previous binary version?')
        if not confirmed:
            return
        try:
            self.stop_torrserver()
            time.sleep(1)
            bin_path = self._get_binary_path()
            shutil.copy2(bak_path, bin_path)
            if not IS_WINDOWS:
                try:
                    os.chmod(bin_path, 0o755)
                except Exception as e:
                    xbmc.log(f"[{ADDON_ID}] chmod error: {e}", xbmc.LOGERROR)
            xbmc.log(f"[{ADDON_ID}] Rollback efectuat din {bak_path}", xbmc.LOGINFO)
            if self.auto_update:
                self._ignore_settings_change += 1
                xbmcaddon.Addon(ADDON_ID).setSetting('auto_update', 'false')
                self.auto_update = False
                xbmc.log(f"[{ADDON_ID}] Auto-update dezactivat dupa rollback", xbmc.LOGINFO)
            self.start_torrserver()
            notify('Rollback successful! Auto-update disabled.', 4000)
        except Exception as e:
            xbmc.log(f"[{ADDON_ID}] Eroare rollback: {str(e)}", xbmc.LOGERROR)
            notify(f'Rollback failed: {str(e)}', 4000)
            self.start_torrserver()

    def delete_backup(self):
        if IS_ANDROID:
            xbmc.log(f"[{ADDON_ID}] Android: backupul binarului YouROK nu se foloseste", xbmc.LOGINFO)
            return
        bak_path = self._get_binary_path() + '.bak'
        if not os.path.exists(bak_path):
            notify('No backup file found to delete.', 4000)
            return
        try:
            os.remove(bak_path)
            xbmc.log(f"[{ADDON_ID}] Backup deleted: {bak_path}", xbmc.LOGINFO)
            notify('Backup file deleted successfully.', 3000)
        except Exception as e:
            xbmc.log(f"[{ADDON_ID}] Error deleting backup: {str(e)}", xbmc.LOGERROR)
            notify(f'Failed to delete backup: {str(e)}', 4000)

    def reset_settings(self):
        confirmed = xbmcgui.Dialog().yesno('TorrServer', 'Reset all settings to default values?\n\nThis will restart the service.')
        if not confirmed:
            return
        a = xbmcaddon.Addon(ADDON_ID)
        DEFAULT_SETTINGS = {
            'torrserver_port': '8090',
            'download_path': '',
            'torrent_disconnect_timeout': '30',
            'responsive_mode': 'true',
            'remove_cache_on_drop': 'false',
            'enable_debug': 'false',
            'cache_size': '64',
            'use_ram': 'true',
            'reader_read_ahead': '95',
            'preload_cache': '50',
            'retrackers_mode': '1',
            'force_encrypt': 'false',
            'enable_dht': 'true',
            'enable_upnp': 'true',
            'disable_pex': 'false',
            'disable_tcp': 'false',
            'disable_utp': 'false',
            'disable_upload': 'false',
            'enable_ipv6': 'false',
            'connections_limit': '25',
            'peers_listen_port': '0',
            'download_rate': '0',
            'upload_rate': '0',
            'enable_dlna': 'false',
            'friendly_name': 'TorrServer',
            'enable_auth': 'false',
            'username': '',
            'password': '',
            'auto_update': 'true',
            'show_version_on_start': 'true',
            'notify_update_on_start': 'true'
        }
        for key, value in DEFAULT_SETTINGS.items():
            a.setSetting(key, value)
        xbmc.log(f"[{ADDON_ID}] All settings reset to defaults", xbmc.LOGINFO)
        notify('Settings reset to defaults. Service will restart.', 4000)
        self._ignore_settings_change += 1
        self.stop_torrserver()
        time.sleep(2)
        self.read_settings()
        self.start_torrserver()

    def start_torrserver(self):
        try:
            if not self.ensure_executable():
                xbmc.log(f"[{ADDON_ID}] Binarul nu e disponibil, abort", xbmc.LOGERROR)
                return
            os.makedirs(ADDON_DATA, exist_ok=True)
            # Scriem accs.db înainte de start (TorrServer îl citește o singură dată la pornire)
            if self.enable_auth and self.username and self.password:
                accs = {self.username: self.password}
                with open(os.path.join(ADDON_DATA, 'accs.db'), 'w') as f:
                    json.dump(accs, f)
                xbmc.log(f"[{ADDON_ID}] accs.db scris pentru user: {self.username}", xbmc.LOGINFO)
            else:
                accs_path = os.path.join(ADDON_DATA, 'accs.db')
                if os.path.exists(accs_path):
                    os.remove(accs_path)
            if IS_ANDROID:
                self._start_android_torrserver()
                return
            cmd = [self._get_binary_path(), "--path", ADDON_DATA, "--port", str(self.port)]
            if self.enable_auth and self.username and self.password:
                cmd.append("--httpauth")
            kwargs = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "stdin": subprocess.DEVNULL}
            if IS_WINDOWS:
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

            xbmc.log(f"[{ADDON_ID}] Executa: {' '.join(cmd)}", xbmc.LOGINFO)
            self.process = subprocess.Popen(cmd, **kwargs)
            time.sleep(0.5)
            if self.process.poll() is not None:
                xbmc.log(f"[{ADDON_ID}] TorrServer a murit imediat dupa pornire!", xbmc.LOGERROR)
                return

            with open(PID_FILE, 'w') as f:
                f.write(str(self.process.pid))
            xbmc.log(f"[{ADDON_ID}] TorrServer pornit PID={self.process.pid} Port={self.port}", xbmc.LOGINFO)
            if self.wait_for_server(timeout=20):
                self._update_version_setting()
                if not self.apply_settings_via_api():
                    xbmc.log(f"[{ADDON_ID}] Setarile API au esuat", xbmc.LOGWARNING)
                threading.Thread(target=self._check_update_on_start, daemon=True).start()
            else:
                xbmc.log(f"[{ADDON_ID}] Serverul nu a pornit in timp util", xbmc.LOGERROR)
        except Exception as e:
            xbmc.log(f"[{ADDON_ID}] Eroare la pornire: {str(e)}", xbmc.LOGERROR)

    def stop_torrserver(self):
        if IS_ANDROID:
            self._stop_android_torrserver()
        if self.process:
            try:
                if self.process.poll() is None:
                    self.process.terminate()
                    try:
                        self.process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
            except Exception as e:
                xbmc.log(f"[{ADDON_ID}] Eroare oprire proces: {str(e)}", xbmc.LOGWARNING)
            xbmc.log(f"[{ADDON_ID}] TorrServer oprit", xbmc.LOGINFO)
            self.process = None
        if os.path.exists(PID_FILE):
            os.remove(PID_FILE)

    def onSettingsChanged(self):
        if self._ignore_settings_change > 0:
            self._ignore_settings_change -= 1
            return
        a = _addon

        if a.getSetting('installed_version') != self._last_installed_version_text:
            self._ignore_settings_change += 1
            a.setSetting('installed_version', self._last_installed_version_text)
            xbmc.log(f"[{ADDON_ID}] Campul informativ 'Versiune instalata' a fost restaurat", xbmc.LOGINFO)
            return

        if a.getSetting('do_rollback') == 'true':
            self._ignore_settings_change += 1
            a.setSetting('do_rollback', 'false')
            threading.Thread(target=self.rollback, daemon=True).start()
            return

        if a.getSetting('select_version') == 'true':
            self._ignore_settings_change += 1
            a.setSetting('select_version', 'false')
            threading.Thread(target=self.show_version_dialog, daemon=True).start()
            return

        if a.getSetting('delete_backup') == 'true':
            self._ignore_settings_change += 1
            a.setSetting('delete_backup', 'false')
            threading.Thread(target=self.delete_backup, daemon=True).start()
            return

        if a.getSetting('reset_settings') == 'true':
            self._ignore_settings_change += 1
            a.setSetting('reset_settings', 'false')
            threading.Thread(target=self.reset_settings, daemon=True).start()
            return

        xbmc.log(f"[{ADDON_ID}] Setari modificate, restart server", xbmc.LOGINFO)
        self._ignore_settings_change += 1
        self.stop_torrserver()
        time.sleep(3)
        self.read_settings()
        # Override auth direct din settings.xml (evita cache Kodi care poate fi invechit)
        try:
            import xml.etree.ElementTree as ET
            xml_path = os.path.join(ADDON_DATA, 'settings.xml')
            if os.path.exists(xml_path):
                tree = ET.parse(xml_path)
                root = tree.getroot()
                for setting in root.findall('setting'):
                    sid = setting.get('id', '')
                    if sid == 'enable_auth':
                        self.enable_auth = (setting.text or '').strip() == 'true'
                    elif sid == 'username':
                        self.username = (setting.text or '').strip()
                    elif sid == 'password':
                        self.password = (setting.text or '').strip()
                xbmc.log(f"[{ADDON_ID}] Auth din XML: enable={self.enable_auth} user={self.username}", xbmc.LOGINFO)
        except Exception as ex:
            xbmc.log(f"[{ADDON_ID}] Eroare citire auth din XML: {ex}", xbmc.LOGERROR)
        self.start_torrserver()

    def onAbortRequested(self):
        xbmc.log(f"[{ADDON_ID}] Kodi se inchide, opresc TorrServer...", xbmc.LOGINFO)
        self.stop_torrserver()

    def run(self):
        self.start_torrserver()
        cleanup_interval = 0
        while not self.abortRequested():
            if self.waitForAbort(5):
                break
            if self.auto_cleanup_hours > 0:
                cleanup_interval += 5
                if cleanup_interval >= 600:
                    cleanup_interval = 0
                    threading.Thread(target=self._cleanup_old_torrents, daemon=True).start()
        self.stop_torrserver()
        xbmc.log(f"[{ADDON_ID}] Serviciu oprit complet", xbmc.LOGINFO)


if __name__ == '__main__':
    service = TorrServerService()
    service.run()