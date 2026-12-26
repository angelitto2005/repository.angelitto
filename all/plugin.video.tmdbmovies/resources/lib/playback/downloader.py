import xbmc
import xbmcgui
import xbmcaddon
import xbmcvfs
import os
import requests
import time
import re
from urllib.parse import parse_qsl, urljoin, urlparse
from resources.lib.core.config import ADDON, get_downloads_root, get_download_split_roots, get_all_downloads_roots, join_download_path, get_download_file_size
from resources.lib.core.utils import clean_text

# Definim iconita local
TMDbmovies_ICON = os.path.join(ADDON.getAddonInfo('path'), 'icon.png')

# verify=False is deliberate (some HTTP sources have bad certificates); keep the log clean.
try:
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
except Exception:
    pass

# CULORI UI
COL_HEADER = "FFFDBD01"
COL_PCT = "yellow"
COL_TXT = "cyan"
COL_SPEED = "lime"

# PRAG MINIM VALIDARE (5 MB)
MIN_FILE_SIZE = 5 * 1024 * 1024 

# --- FUNCTII FORMATARE ---
def format_size_stable(size_bytes):
    mb = size_bytes / (1024 * 1024)
    if mb < 1000: return f"{int(mb)} MB"
    else: return f"{mb/1024:.2f} GB"

def format_speed_stable(bytes_per_sec):
    return f"{bytes_per_sec/(1024*1024):.1f} MB/s"

def get_dl_id(tmdb_id, c_type, season=None, episode=None):
    if c_type == 'movie':
        return f"dl_movie_{tmdb_id}"
    else:
        return f"dl_tv_{tmdb_id}_{season}_{episode}"

def _alt_numbering(tmdb_id, season, episode):
    """Alternate episode numbering for anime (same rule the player uses)."""
    if not (tmdb_id and season and episode):
        return None, None
    try:
        win = xbmcgui.Window(10000)
        prop = win.getProperty('tmdbmovies.alt_numbering') or ''
        om, _, am = prop.partition('=')
        o = om.split(':'); a = am.split(':')
        if len(o) == 3 and len(a) == 2 and o == [str(tmdb_id), str(season), str(episode)]:
            return int(a[0]), int(a[1])
    except Exception:
        pass
    try:
        if ADDON.getSetting('anime_alt_numbering') == 'true':
            from resources.lib.api.tmdb_api import get_episode_numbering_map
            m = get_episode_numbering_map(tmdb_id) or {}
            a = m.get((int(season), int(episode)))
            if a and tuple(a) != (int(season), int(episode)):
                return int(a[0]), int(a[1])
    except Exception:
        pass
    return None, None


def start_download_thread(url, title, year, tmdb_id, c_type, season=None, episode=None, release_name=None,
                          provider_id='', usenet=None, alt_season=None, alt_episode=None):
    if provider_id.startswith('p2p_') or url.startswith('magnet:'):
        xbmcgui.Dialog().notification("Download", "Not available for P2P sources", xbmcgui.NOTIFICATION_ERROR)
        return
    usenet_meta = usenet if isinstance(usenet, dict) else {}
    if provider_id == 'usenet_nzb' and not usenet_meta.get('nzb_url'):
        xbmcgui.Dialog().notification("Download", "This Usenet source has no NZB link", xbmcgui.NOTIFICATION_ERROR)
        return
    extra_headers = {}
    if provider_id == 'easynews_direct':
        try:
            from resources.lib.api.easynews_direct import auth_headers
            extra_headers = auth_headers()
        except Exception:
            pass
    unique_id = get_dl_id(tmdb_id, c_type, season, episode)
    window = xbmcgui.Window(10000)
    window.setProperty(unique_id, 'active')
    window.clearProperty(f"{unique_id}_stop")
    
    import threading
    t = threading.Thread(target=_download_worker, args=(url, title, year, tmdb_id, c_type, season, episode, release_name, extra_headers, usenet_meta, alt_season, alt_episode))
    t.daemon = True
    t.start()

def _download_worker(url, title, year, tmdb_id, c_type, season, episode, release_name, extra_headers=None, usenet=None, alt_season=None, alt_episode=None):
    unique_id = get_dl_id(tmdb_id, c_type, season, episode)
    window = xbmcgui.Window(10000)
    usenet_meta = usenet if isinstance(usenet, dict) else {}
    
    # 1. Path Configuration
    is_tv = season and episode and str(season) != '0' and str(episode) != '0'
    _split = get_download_split_roots()
    if _split:
        downloads_dir = _split[1] if is_tv else _split[0]
    else:
        downloads_dir = get_downloads_root()

    folder_title = clean_text(title)
    if is_tv:
        display_title = f"{title} S{int(season):02d}E{int(episode):02d}"
    else:
        display_title = title

    if year and str(year).strip() not in ('', 'None'):
        folder_name = f"{folder_title} ({year})"
    else:
        folder_name = folder_title

    if is_tv:
        if _split:
            content_dir = join_download_path(downloads_dir, folder_name, f"Season {int(season)}")
        else:
            content_dir = join_download_path(downloads_dir, 'TV Shows', folder_name, f"Season {int(season)}")
    else:
        if _split:
            content_dir = join_download_path(downloads_dir, folder_name)
        else:
            content_dir = join_download_path(downloads_dir, 'Movies', folder_name)

    if not xbmcvfs.exists(content_dir):
        xbmcvfs.mkdirs(content_dir)
    xbmc.log(f"[DOWNLOAD] Dir: {content_dir} exists={xbmcvfs.exists(content_dir)}", xbmc.LOGINFO)

    try:
        _probe_path = join_download_path(content_dir, '.writetest')
        _probe = xbmcvfs.File(_probe_path, 'w')
        _probe.write('ok')
        _probe.close()
        _writable = True
    except Exception as e:
        xbmc.log(f"[DOWNLOAD] Write probe failed in {content_dir}: {e}", xbmc.LOGERROR)
        _writable = False
    if _writable:
        try:
            xbmcvfs.delete(_probe_path)
        except:
            pass

    if not _writable:
        xbmc.log(f"[DOWNLOAD] Cannot write to folder: {content_dir}", xbmc.LOGERROR)
        xbmcgui.Dialog().notification("Download Failed", "Cannot write to the download folder. Check the path and permissions.", xbmcgui.NOTIFICATION_ERROR)
        window.clearProperty(unique_id)
        window.clearProperty(f"{unique_id}_stop")
        return
        
    # Filename
    if release_name:
        final_filename = clean_text(release_name)
        if not final_filename.lower().endswith(('.mkv', '.mp4', '.avi', '.ts')):
            final_filename += ".mkv"
        if len(final_filename) < 5: final_filename = None
    else:
        final_filename = None

    if not final_filename:
        if season and episode:
            final_filename = f"{folder_title}.S{int(season):02d}E{int(episode):02d}.mkv"
        else:
            final_filename = f"{folder_title} ({year}).mkv"

    # A season pack keeps the pack name: add the episode code so episodes do not overwrite each other.
    if usenet_meta and is_tv and final_filename:
        _base, _ext = os.path.splitext(final_filename)
        if not re.search(r'(?i)(s\d{1,2}[ ._-]?e\d{1,2}|\b\d{1,2}x\d{1,2}\b)', _base):
            final_filename = f"{_base}.S{int(season):02d}E{int(episode):02d}{_ext or '.mkv'}"

    file_path = join_download_path(content_dir, final_filename)
    
    # 2. Parsare URL
    real_url = url.split('|')[0]
    headers = {}
    if '|' in url:
        try: headers = dict(parse_qsl(url.split('|')[1]))
        except: pass
    if 'User-Agent' not in headers:
        headers['User-Agent'] = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'
    if extra_headers:
        headers.update(extra_headers)

    xbmc.log(f"[DOWNLOAD] Start: {file_path}", xbmc.LOGINFO)

    # 3. HLS Detection — doar indicatori siguri (playlist e prea vag)
    is_hls = '.m3u8' in real_url.lower() or '/api/hls' in real_url.lower() or 'meowserver' in real_url.lower()
    if is_hls:
        xbmc.log(f"[DOWNLOAD] HLS detected in URL: {real_url[:200]}", xbmc.LOGINFO)

    # --- LOGICA NOTIFICARE START ---
    try:
        show_ui = ADDON.getSetting('show_download_progress') == 'true'
    except: show_ui = True

    bg = None
    if show_ui:
        # Cream bara imediat
        bg = xbmcgui.DialogProgressBG()
        bg.create(f"[COLOR {COL_HEADER}]Download[/COLOR]", f"Connecting: [COLOR {COL_TXT}]{final_filename}[/COLOR]")
    else:
        # Notificare Toast (Doar daca bara e OFF)
        header_msg = f"[B][COLOR {COL_HEADER}]Download Started[/COLOR][/B]"
        xbmcgui.Dialog().notification(header_msg, f"[COLOR {COL_TXT}]{final_filename}[/COLOR]", TMDbmovies_ICON, 3000, False)

    usenet_session = None
    try:
        if usenet_meta and usenet_meta.get('nzb_url'):
            _nzb = usenet_meta.get('nzb_url', '')
            _idx = str(usenet_meta.get('indexer') or '').strip()
            _as, _ae = alt_season, alt_episode
            if is_tv and _as is None:
                _as, _ae = _alt_numbering(tmdb_id, season, episode)
            if bg:
                bg.update(0, heading=f"[COLOR {COL_HEADER}]Download: {display_title}[/COLOR]",
                          message="Opening Usenet release...")
            try:
                from resources.lib.usenet import server as _usenet_server
                real_url, _why = _usenet_server.prepare_stream(
                    _nzb, season=season, episode=episode,
                    alt_season=_as, alt_episode=_ae, indexer_name=_idx)
            except Exception as _e:
                real_url, _why = '', str(_e)[:90]
            if not real_url:
                if bg: bg.close()
                xbmc.log(f"[DOWNLOAD] Usenet release could not be opened: {_why}", xbmc.LOGERROR)
                xbmcgui.Dialog().notification("Download Failed", _why or "The Usenet release could not be opened", xbmcgui.NOTIFICATION_ERROR)
                try: _remove_folder_if_empty(file_path)
                except: pass
                return
            _sp = urlparse(real_url)
            _segs = [p for p in _sp.path.split('/') if p]
            if len(_segs) >= 2 and _segs[0] == 'stream':
                usenet_session = ('%s://%s' % (_sp.scheme, _sp.netloc), _segs[1])
            is_hls = False
            headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
            xbmc.log(f"[DOWNLOAD] Usenet stream: {real_url[:160]}", xbmc.LOGINFO)
        if is_hls:
            _download_hls_stream(real_url, headers, file_path, display_title, final_filename, bg, window, unique_id)
        else:
            _download_direct_stream(real_url, headers, file_path, display_title, final_filename, bg, window, unique_id,
                                    read_timeout=90 if usenet_session else 10)
            
    except Exception as e:
        if bg: bg.close()
        xbmc.log(f"[DOWNLOAD] CRASH: {e}", xbmc.LOGERROR)
        xbmcgui.Dialog().notification("Download Failed", "Check the log", xbmcgui.NOTIFICATION_ERROR)
        try: 
            if xbmcvfs.exists(file_path): xbmcvfs.delete(file_path)
            _remove_folder_if_empty(file_path)
        except: pass
    finally:
        if usenet_session:
            try:
                requests.get('%s/close/%s' % usenet_session, timeout=5)
            except Exception:
                pass
        # --- CLEANUP FINAL ---
        window.clearProperty(unique_id)
        window.clearProperty(f"{unique_id}_stop")
        
        # REFRESH LIST
        time.sleep(0.5)
        xbmc.executebuiltin("Container.Refresh")

# UI management.
def manage_progress_ui(bg, percent, display_title, msg, final_filename):
    try:
        show_ui = ADDON.getSetting('show_download_progress') == 'true'
    except:
        show_ui = True

    # 1. Close if setting is OFF
    if not show_ui and bg:
        bg.close()
        return None
    
    # 2. Create if setting is ON and doesn't exist
    if show_ui and not bg:
        bg = xbmcgui.DialogProgressBG()
        bg.create(f"[COLOR {COL_HEADER}]Download[/COLOR]", f"[COLOR {COL_TXT}]{final_filename}[/COLOR]")
    
    # 3. Update
    if show_ui and bg:
        bg.update(percent, heading=f"[COLOR {COL_HEADER}]Download: {display_title}[/COLOR]", message=msg)
        
    return bg

# Cleanup & validate.
def perform_cleanup_if_stopped(window, unique_id, file_path, bg):
    if window.getProperty(f"{unique_id}_stop") == 'true':
        if bg: bg.close()
        xbmc.log(f"[DOWNLOAD] Stop requested via flag. Deleting partial file.", xbmc.LOGINFO)
        
        try:
            if xbmcvfs.exists(file_path):
                xbmcvfs.delete(file_path)
                xbmcgui.Dialog().notification("Download Stopped", "File deleted.", TMDbmovies_ICON, 3000, False)
            
            _remove_folder_if_empty(file_path)
        except: pass
        return True
    return False

def _remove_folder_if_empty(file_path):
    try:
        parent_dir = os.path.dirname(file_path)
        _norm = lambda p: str(p).replace('\\', '/').rstrip('/')
        _roots = [_norm(r) for r in get_all_downloads_roots()]
        while parent_dir and any(_norm(parent_dir).startswith(_r) and _norm(parent_dir) != _r for _r in _roots):
            dirs, files = xbmcvfs.listdir(parent_dir)
            if not dirs and not files:
                xbmcvfs.rmdir(parent_dir)
                xbmc.log(f"[DOWNLOAD] Empty folder removed: {parent_dir}", xbmc.LOGINFO)
                parent_dir = os.path.dirname(parent_dir)
            else:
                break
    except: pass


def cleanup_empty_download_folders():
    """Recursively removes empty folders inside Downloads directory."""
    try:
        for _root in get_all_downloads_roots():
            if not xbmcvfs.exists(_root):
                xbmcvfs.mkdirs(_root)
            else:
                _prune_empty_dirs(_root, _root)
    except Exception as e:
        xbmc.log(f"[DOWNLOAD] Cleanup error: {e}", xbmc.LOGERROR)


def _prune_empty_dirs(path, root):
    """Recursively remove empty subdirectories from bottom up."""
    try:
        dirs, files = xbmcvfs.listdir(path)
        for d in dirs:
            full = os.path.join(path, d)
            _prune_empty_dirs(full, root)
        dirs2, files2 = xbmcvfs.listdir(path)
        if not dirs2 and not files2 and path != root:
            xbmcvfs.rmdir(path)
            xbmc.log(f"[DOWNLOAD] Empty folder pruned: {path}", xbmc.LOGINFO)
    except:
        pass


def _validate_and_finish(file_path, filename):
    try:
        size = get_download_file_size(file_path)
    except Exception as e:
        xbmc.log(f"[DOWNLOAD] Validation error: {e}", xbmc.LOGERROR)
        size = 0
    if size < MIN_FILE_SIZE:
        xbmc.log(f"[DOWNLOAD] File too small ({size} bytes). Deleting invalid file.", xbmc.LOGWARNING)
        try:
            xbmcvfs.delete(file_path)
        except:
            pass
        _remove_folder_if_empty(file_path)
        xbmcgui.Dialog().notification("Error Download", "Invalid file (too small).", TMDbmovies_ICON, 4000, False)
    else:
        _finish_notify(filename)

def _finish_notify(filename):
    header_fin = f"[B][COLOR {COL_HEADER}]Download Complete[/COLOR][/B]"
    msg_fin = f"[B][COLOR {COL_PCT}]100%[/COLOR][/B] • [COLOR {COL_TXT}]{filename}[/COLOR]"
    xbmcgui.Dialog().notification(header_fin, msg_fin, TMDbmovies_ICON, 3000, False)

def _notify_milestone(percent, title):
    # 'percent' passed for logic; fixed values shown for looks.
    
    display_percent = "25"
    if percent >= 75: display_percent = "75"
    elif percent >= 50: display_percent = "50"
    
    header_notif = f"[B][COLOR {COL_HEADER}]Download[/COLOR][/B]"
    msg_notif = f"[B][COLOR {COL_PCT}]{display_percent}%[/COLOR][/B] • [COLOR {COL_TXT}]{title}[/COLOR]"
    xbmcgui.Dialog().notification(header_notif, msg_notif, TMDbmovies_ICON, 2000, False)

# Normal downloader.
def _download_direct_stream(url, headers, file_path, display_title, filename, bg, window, unique_id, read_timeout=10):
    stop_flag = False
    
    # Flags pentru notificari (doar cand BG e off)
    n25 = n50 = n75 = False
    
    try:
        with requests.get(url, headers=headers, stream=True, verify=False, timeout=(10, read_timeout), allow_redirects=True) as r:
            r.raise_for_status()
            
            ctype = r.headers.get('Content-Type', '').lower()
            if 'mpegurl' in ctype:
                r.close()
                _download_hls_stream(url, headers, file_path, display_title, filename, bg, window, unique_id)
                return

            total_size = int(r.headers.get('content-length', 0))
            downloaded = 0
            chunk_size = 1024 * 1024
            
            start_time = time.time()
            last_time = start_time
            last_downloaded = 0
            current_speed = "0.0 MB/s"
            
            with xbmcvfs.File(file_path, 'w') as f:
                for chunk in r.iter_content(chunk_size=chunk_size):
                    if window.getProperty(f"{unique_id}_stop") == 'true':
                        stop_flag = True
                        break

                    if chunk:
                        f.write(chunk)
                        downloaded += len(chunk)
                        
                        current_time = time.time()
                        if current_time - last_time >= 1.0:
                            # 1. Verificam setarea LIVE
                            try:
                                show_ui = ADDON.getSetting('show_download_progress') == 'true'
                            except: show_ui = True

                            # Calcule
                            bytes_diff = downloaded - last_downloaded
                            time_diff = current_time - last_time
                            if time_diff > 0:
                                current_speed = format_speed_stable(bytes_diff / time_diff)
                            last_time = current_time
                            last_downloaded = downloaded
                            
                            downloaded_str = format_size_stable(downloaded)
                            percent = 0
                            
                            if total_size > 0:
                                percent = int((downloaded / total_size) * 100)
                            
                            # --- LOGICA AFISARE ---
                            if show_ui:
                                # Mod Bara
                                if not bg:
                                    bg = xbmcgui.DialogProgressBG()
                                    bg.create(f"[COLOR {COL_HEADER}]Download[/COLOR]", f"[COLOR {COL_TXT}]{filename}[/COLOR]")
                                
                                total_str = format_size_stable(total_size) if total_size > 0 else "?"
                                msg = f"[B][COLOR {COL_PCT}]{percent}%[/COLOR][/B] • {downloaded_str} / {total_str} • [COLOR {COL_SPEED}]{current_speed}[/COLOR]"
                                bg.update(percent, heading=f"[COLOR {COL_HEADER}]Download: {display_title}[/COLOR]", message=msg)
                            else:
                                # Mod Toast (Fara Bara)
                                if bg:
                                    bg.close()
                                    bg = None
                                
                                if total_size > 0:
                                    if percent >= 25 and not n25:
                                        _notify_milestone(percent, display_title)
                                        n25 = True
                                    elif percent >= 50 and not n50:
                                        _notify_milestone(percent, display_title)
                                        n50 = True
                                    elif percent >= 75 and not n75:
                                        _notify_milestone(percent, display_title)
                                        n75 = True

        if stop_flag:
            perform_cleanup_if_stopped(window, unique_id, file_path, bg)
        else:
            if bg: bg.close()
            _validate_and_finish(file_path, filename)
            
    except Exception as e:
        if bg: bg.close()
        raise e

# HLS downloader.
def _parse_hls_playlist(content, base_url):
    """Extrage URL-urile segmentelor dintr-un playlist HLS."""
    segments = []
    for line in content.splitlines():
        line = line.strip()
        if line and not line.startswith('#'):
            if line.startswith('http'): segments.append(line)
            else: segments.append(urljoin(base_url, line))
    return segments

TS_PACKET_SIZE = 188
TS_SYNC = 0x47

# Stream types
STREAM_H264 = 0x1B
STREAM_HEVC = 0x24
STREAM_MPEG2_VIDEO = 0x02
STREAM_AAC = 0x0F
STREAM_AC3 = 0x81
STREAM_EAC3 = 0x87
STREAM_DTS = 0x82
STREAM_DTSHD = 0x86
STREAM_TRUEHD = 0x83
STREAM_MPEG1_AUDIO = 0x03
STREAM_MPEG2_AUDIO = 0x04

def _crc32_mpeg(data):
    """CRC-32/MPEG-2 used by MPEG-TS."""
    crc = 0xFFFFFFFF
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            if crc & 0x80000000:
                crc = (crc << 1) ^ 0x04C11DB7
            else:
                crc <<= 1
            crc &= 0xFFFFFFFF
    return crc

def _make_ts_packet(payload, pid, cc, start=False):
    """Construieste un pachet TS de 188 bytes."""
    buf = bytearray(TS_PACKET_SIZE)
    buf[0] = TS_SYNC
    if start:
        buf[1] = 0x40 | (pid >> 8) & 0x1F  # payload_unit_start_indicator
    else:
        buf[1] = 0x00 | (pid >> 8) & 0x1F
    buf[2] = pid & 0xFF
    buf[3] = 0x10 | (cc & 0x0F)  # payload only
    data_len = min(len(payload), TS_PACKET_SIZE - 4)
    buf[4:4+data_len] = payload[:data_len]
    return bytes(buf)

def _build_pat(prog_num, pmt_pid):
    """Construieste sectiunea PAT (fara header TS)."""
    section_data = bytearray()
    section_data.append(0x00)  # table_id
    # section_length (filled later)
    section_data.extend([0, 0])
    section_data.extend([0, 1])  # transport_stream_id
    section_data.append(0xC3)  # version_number=0, current_next_indicator=1
    section_data.append(0)  # section_number
    section_data.append(0)  # last_section_number
    # program_number + PMT_PID
    section_data.append((prog_num >> 8) & 0xFF)
    section_data.append(prog_num & 0xFF)
    section_data.append(0xE0 | ((pmt_pid >> 8) & 0x1F))
    section_data.append(pmt_pid & 0xFF)
    section_length = len(section_data) - 3 + 4  # +4 for CRC
    section_data[1] = 0xB0 | ((section_length >> 8) & 0x0F)
    section_data[2] = section_length & 0xFF
    # CRC
    crc = _crc32_mpeg(section_data)
    section_data.extend([(crc >> 24) & 0xFF, (crc >> 16) & 0xFF, (crc >> 8) & 0xFF, crc & 0xFF])
    return bytes(section_data)

def _build_pmt(streams, pcr_pid):
    """Construieste sectiunea PMT. streams = [(stream_type, pid)]."""
    section_data = bytearray()
    section_data.append(0x02)  # table_id
    section_data.extend([0, 0])  # section_length placeholder
    section_data.append(1)  # program_number
    section_data.append(0xC3)  # version_number=0, current_next=1
    section_data.append(0)  # section_number
    section_data.append(0)  # last_section_number
    section_data.append(0xE0 | ((pcr_pid >> 8) & 0x1F))
    section_data.append(pcr_pid & 0xFF)
    section_data.extend([0, 0])  # program_info_length = 0
    for st, spid in streams:
        section_data.append(st)
        section_data.append(0xE0 | ((spid >> 8) & 0x1F))
        section_data.append(spid & 0xFF)
        section_data.extend([0, 0])  # ES_info_length = 0
    section_length = len(section_data) - 3 + 4
    section_data[1] = 0xB0 | ((section_length >> 8) & 0x0F)
    section_data[2] = section_length & 0xFF
    crc = _crc32_mpeg(section_data)
    section_data.extend([(crc >> 24) & 0xFF, (crc >> 16) & 0xFF, (crc >> 8) & 0xFF, crc & 0xFF])
    return bytes(section_data)

def _parse_pat(ts_data):
    """Parseaza primul PAT din date TS. Returneaza (program_number, pmt_pid) sau (0,0)."""
    for i in range(0, len(ts_data) - TS_PACKET_SIZE + 1, TS_PACKET_SIZE):
        if ts_data[i] != TS_SYNC: continue
        pid = ((ts_data[i+1] & 0x1F) << 8) | ts_data[i+2]
        if pid != 0x0000: continue
        off = 4
        if ts_data[i+3] & 0x20:  # adaptation field
            off += 1 + ts_data[i+4]
        if off + 1 >= TS_PACKET_SIZE: continue
        if not (ts_data[i+off] & 0x40): continue  # payload_unit_start_indicator
        pointer = ts_data[i+off+1]
        sec_start = i + off + 2 + pointer
        if sec_start + 7 > len(ts_data): continue
        sec = ts_data[sec_start:sec_start+8]
        prog_num = (sec[3] << 8) | sec[4]
        if prog_num == 0: continue
        pmt_pid = ((sec[5] & 0x1F) << 8) | sec[6]
        return prog_num, pmt_pid
    return 0, 0

def _parse_pmt(ts_data, pmt_pid):
    """Parseaza PMT din date TS. Returneaza [(stream_type, pid)]."""
    streams = []
    for i in range(0, len(ts_data) - TS_PACKET_SIZE + 1, TS_PACKET_SIZE):
        if ts_data[i] != TS_SYNC: continue
        pid = ((ts_data[i+1] & 0x1F) << 8) | ts_data[i+2]
        if pid != pmt_pid: continue
        off = 4
        if ts_data[i+3] & 0x20:
            off += 1 + ts_data[i+4]
        if off + 1 >= TS_PACKET_SIZE: continue
        if not (ts_data[i+off] & 0x40): continue
        pointer = ts_data[i+off+1]
        sec_start = off + 2 + pointer
        if sec_start + 12 > TS_PACKET_SIZE: continue
        sec = ts_data[i+sec_start:i+sec_start+12]
        p_info_len = ((sec[7] & 0x0F) << 8) | sec[8]
        es_off = 9 + p_info_len
        es_data = ts_data[i+sec_start+es_off:i+TS_PACKET_SIZE]
        # Modeleaza sectiuni care continua in pachetul urmator (simplist: doar primul pachet)
        while len(es_data) >= 5:
            st = es_data[0]
            spid = ((es_data[1] & 0x1F) << 8) | es_data[2]
            es_info_len = ((es_data[3] & 0x0F) << 8) | es_data[4]
            streams.append((st, spid))
            es_data = es_data[5 + es_info_len:]
        if streams:
            break
    return streams

def _strip_psi(ts_data, pmt_pids):
    """Elimina PAT (PID 0x0000) si PMT (PIDuri din set) din datele TS."""
    result = bytearray()
    kill_pids = {0x0000}
    if pmt_pids:
        kill_pids.update(pmt_pids)
    for i in range(0, len(ts_data) - TS_PACKET_SIZE + 1, TS_PACKET_SIZE):
        if ts_data[i] != TS_SYNC:
            # packet not aligned, fall back to scan
            break
        pid = ((ts_data[i+1] & 0x1F) << 8) | ts_data[i+2]
        if pid in kill_pids:
            continue
        result.extend(ts_data[i:i+TS_PACKET_SIZE])
    if len(result) == 0:
        # fallback: no alignment, return all
        return ts_data
    return bytes(result)

def _dl_seg(seg_url, seg_headers, window, unique_id):
    """Descarca un segment HLS. Returneaza bytes sau None."""
    for attempt in range(3):
        if window.getProperty(f"{unique_id}_stop") == 'true':
            return None
        try:
            with requests.get(seg_url, headers=seg_headers, stream=True, verify=False, timeout=10) as seg_r:
                if seg_r.status_code == 200:
                    return seg_r.content
                elif seg_r.status_code in [429, 503]:
                    xbmc.sleep(1500)
        except:
            xbmc.sleep(800)
    return None

def _download_hls_stream(url, headers, file_path, display_title, filename, bg, window, unique_id):
    xbmc.log("[DOWNLOAD] Detected HLS Stream.", xbmc.LOGINFO)
    
    seg_headers = dict(headers)
    if 'Referer' not in seg_headers:
        seg_headers['Referer'] = url.split('|')[0] if '|' in url else url
    
    import urllib.parse
    try:
        r = requests.get(url, headers=headers, verify=False, timeout=15)
        content = r.text
    except Exception as e:
        xbmc.log(f"[DOWNLOAD] HLS master playlist error: {e}", xbmc.LOGWARNING)
        if bg: bg.close()
        xbmcgui.Dialog().notification("Error", "HLS master fetch failed", xbmcgui.NOTIFICATION_ERROR)
        return
    
    actual_m3u8_url = url
    if '?url=' in url or '&url=' in url:
        try:
            parsed_qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            if 'url' in parsed_qs:
                actual_m3u8_url = parsed_qs['url'][0]
        except: pass
    
    base_url = actual_m3u8_url.rsplit('/', 1)[0] + '/'
    
    video_segments = []
    audio_segments = []
    
    if '#EXT-X-STREAM-INF' not in content:
        video_segments = _parse_hls_playlist(content, base_url)
    else:
        lines = content.splitlines()
        best_bandwidth = 0
        best_url = None
        audio_url = None
        for i, line in enumerate(lines):
            if '#EXT-X-MEDIA:TYPE=AUDIO' in line:
                uri_match = re.search(r'URI="([^"]+)"', line)
                default_match = re.search(r'DEFAULT=(\w+)', line)
                if uri_match and (not default_match or default_match.group(1) == 'YES'):
                    au = uri_match.group(1)
                    if not au.startswith('http'): au = urllib.parse.urljoin(base_url, au)
                    audio_url = au
            elif '#EXT-X-STREAM-INF' in line:
                bw_match = re.search(r'BANDWIDTH=(\d+)', line)
                bw = int(bw_match.group(1)) if bw_match else 0
                if i + 1 < len(lines):
                    pl_url = lines[i+1].strip()
                    if not pl_url.startswith('#'):
                        if bw > best_bandwidth:
                            best_bandwidth = bw
                            best_url = pl_url
        
        if best_url:
            if not best_url.startswith('http'): best_url = urllib.parse.urljoin(base_url, best_url)
            try:
                r_v = requests.get(best_url, headers=seg_headers, verify=False, timeout=10)
                video_base = best_url.rsplit('/', 1)[0] + '/'
                video_segments = _parse_hls_playlist(r_v.text, video_base)
            except:
                pass
        
        if audio_url:
            try:
                r_a = requests.get(audio_url, headers=seg_headers, verify=False, timeout=10)
                audio_base = audio_url.rsplit('/', 1)[0] + '/'
                audio_segments = _parse_hls_playlist(r_a.text, audio_base)
            except:
                pass
    
    if not video_segments:
        if bg: bg.close()
        xbmcgui.Dialog().notification("Error", "HLS without segments", xbmcgui.NOTIFICATION_ERROR)
        return
    
    total_video = len(video_segments)
    total_audio = len(audio_segments)
    total_segments = max(total_video, total_audio) if audio_segments else total_video
    has_audio = total_audio > 0
    
    if has_audio:
        xbmc.log(f"[DOWNLOAD] HLS audio group found ({total_audio} audio, {total_video} video segments)", xbmc.LOGINFO)
    
    # --- Descarca primul segment video si audio in memorie pentru a descoperi PIDs ---
    video0_data = _dl_seg(video_segments[0], seg_headers, window, unique_id)
    if video0_data is None:
        if bg: bg.close()
        xbmcgui.Dialog().notification("Error", "HLS first segment failed", xbmcgui.NOTIFICATION_ERROR)
        return
    
    audio0_data = b""
    if has_audio:
        a0 = _dl_seg(audio_segments[0], seg_headers, window, unique_id)
        if a0 is not None:
            audio0_data = a0
    
    # Parseaza PAT/PMT din primul segment video
    prog_num, pmt_pid_v = _parse_pat(video0_data)
    if prog_num == 0:
        prog_num = 1  # fallback
    streams_v = _parse_pmt(video0_data, pmt_pid_v) if pmt_pid_v else []
    
    # Parseaza PAT/PMT din primul segment audio (daca exista)
    streams_a = []
    pmt_pid_a = 0
    if audio0_data:
        _, pmt_pid_a = _parse_pat(audio0_data)
        streams_a = _parse_pmt(audio0_data, pmt_pid_a) if pmt_pid_a else []
    
    # Construieste lista unificata de streamuri: video + audio
    seen_pids = set()
    merged_streams = []
    pcr_pid = 0
    for st, spid in streams_v + streams_a:
        if spid not in seen_pids:
            seen_pids.add(spid)
            merged_streams.append((st, spid))
            if pcr_pid == 0 and st in (STREAM_H264, STREAM_HEVC, STREAM_MPEG2_VIDEO):
                pcr_pid = spid
    
    if pcr_pid == 0 and merged_streams:
        pcr_pid = merged_streams[0][1]
    
    pmt_pid = max(0x1001, (prog_num << 8) | 0x01)
    
    # Construieste noile pachete PAT + PMT
    pat_section = _build_pat(prog_num, pmt_pid)
    pmt_section = _build_pmt(merged_streams, pcr_pid)
    
    pat_packet = _make_ts_packet(pat_section, 0x0000, 0, start=True)
    pmt_cc = 1
    pmt_packets = []
    # Imparte sectiunea PMT in pachete de 184 bytes (188-4 header)
    remaining = pmt_section
    first = True
    while remaining:
        chunk = remaining[:184]
        remaining = remaining[184:]
        pmt_packets.append(_make_ts_packet(chunk, pmt_pid, pmt_cc, start=first))
        pmt_cc = (pmt_cc + 1) & 0x0F
        first = False
    
    # Pregateste PSI strip pentru primele segmente
    all_pmt_pids = {pmt_pid_v} if pmt_pid_v else set()
    if pmt_pid_a:
        all_pmt_pids.add(pmt_pid_a)
    
    video0_stripped = _strip_psi(video0_data, all_pmt_pids)
    audio0_stripped = _strip_psi(audio0_data, all_pmt_pids) if audio0_data else b""
    
    # --- Scriere fisier ---
    with xbmcvfs.File(file_path, 'w') as f_out:
        # 1. Scrie noul PAT + PMT (cu toate streamurile reunite)
        f_out.write(pat_packet)
        for pkt in pmt_packets:
            f_out.write(pkt)
        
        # 2. Scrie datele primului segment video (fara PAT/PMT)
        f_out.write(video0_stripped)
        start_offset = len(pat_packet) + len(b''.join(pmt_packets)) + len(video0_stripped)
        
        # 3. Scrie datele primului segment audio (fara PAT/PMT)
        if audio0_stripped:
            f_out.write(audio0_stripped)
        
        downloaded_bytes = len(pat_packet) + len(b''.join(pmt_packets)) + len(video0_stripped) + len(audio0_stripped)
        start_time = time.time()
        last_time = start_time
        last_downloaded_bytes = downloaded_bytes
        current_speed = "0.0 MB/s"
        stop_flag = False
        consecutive_errors = 0
        
        # 4. Segmentele ramase (i=1..N) cu PSI strip
        for i in range(1, total_segments):
            if window.getProperty(f"{unique_id}_stop") == 'true':
                stop_flag = True; break
            
            sz_v = 0
            if i < total_video:
                d = _dl_seg(video_segments[i], seg_headers, window, unique_id)
                if d:
                    d = _strip_psi(d, all_pmt_pids)
                    f_out.write(d)
                    sz_v = len(d)
                else:
                    consecutive_errors += 1
                    if consecutive_errors > 8:
                        break
                    continue
            
            sz_a = 0
            if has_audio and i < total_audio:
                d = _dl_seg(audio_segments[i], seg_headers, window, unique_id)
                if d:
                    d = _strip_psi(d, all_pmt_pids)
                    f_out.write(d)
                    sz_a = len(d)
                else:
                    consecutive_errors += 1
                    if consecutive_errors > 8:
                        break
                    continue
            
            consecutive_errors = 0
            downloaded_bytes += sz_v + sz_a
            
            if i % 5 == 0 or i == total_segments - 1:
                current_time = time.time()
                if current_time - last_time >= 1.0:
                    bytes_diff = downloaded_bytes - last_downloaded_bytes
                    time_diff = current_time - last_time
                    if time_diff > 0: current_speed = format_speed_stable(bytes_diff / time_diff)
                    last_time = current_time
                    last_downloaded_bytes = downloaded_bytes
                    pct = int(((i + 1) / total_segments) * 100)
                    down_str = format_size_stable(downloaded_bytes)
                    msg = f"[B][COLOR {COL_PCT}]{pct}%[/COLOR][/B] • {down_str} • [COLOR {COL_SPEED}]{current_speed}[/COLOR]"
                    if has_audio: msg += " • [COLOR cyan]AUDIO[/COLOR]"
                    if bg:
                        bg.update(pct, heading=f"[COLOR {COL_HEADER}]Download: {display_title}[/COLOR]", message=msg)
    
    if not stop_flag:
        if bg: bg.close()
        _validate_and_finish(file_path, filename)
    else:
        if bg: bg.close()
        try:
            if xbmcvfs.exists(file_path): xbmcvfs.delete(file_path)
        except: pass