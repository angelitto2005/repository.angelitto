# -*- coding: utf-8 -*-
import xbmc, xbmcgui, xbmcvfs, xbmcaddon
import os
import re

_SECRET_URL_RE = re.compile(r'//[^/\s]+@')
_SECRET_QUERY_RE = re.compile(
    r'(?i)([?&](?:token|key|api[_-]?key|password|pass|sig|signature|auth|expires|hdnts)=)[^&\s]+')

def _mask_secrets(msg):
    text = msg.decode('utf-8', 'ignore') if isinstance(msg, bytes) else str(msg)
    text = _SECRET_URL_RE.sub('//***:***@', text)
    return _SECRET_QUERY_RE.sub(r'\1***', text)

_CP1252_BYTE = {}
for _i in range(256):
    try:
        _CP1252_BYTE[bytes([_i]).decode('cp1252')] = _i
    except UnicodeDecodeError:
        pass

def repair_mojibake(text):
    """Repair UTF-8 text that was mistakenly decoded as Windows-1252 (e.g. 'â™ª' -> '♪')."""
    if not text:
        return text
    text = text.lstrip('\ufeff')
    out = []
    i = 0
    n = len(text)
    while i < n:
        first_byte = _CP1252_BYTE.get(text[i])
        if first_byte is not None and 0xC2 <= first_byte <= 0xF4:
            if first_byte <= 0xDF:
                needed = 2
            elif first_byte <= 0xEF:
                needed = 3
            else:
                needed = 4
            if i + needed <= n:
                raw = [first_byte]
                ok = True
                for j in range(1, needed):
                    next_byte = _CP1252_BYTE.get(text[i + j])
                    if next_byte is None or not (0x80 <= next_byte <= 0xBF):
                        ok = False
                        break
                    raw.append(next_byte)
                if ok:
                    try:
                        out.append(bytes(raw).decode('utf-8'))
                        i += needed
                        continue
                    except UnicodeDecodeError:
                        pass
        out.append(text[i])
        i += 1
    return ''.join(out)

def upload_logfile():
    """Reads the kodi.log file and uploads it to paste.kodi.tv"""
    import requests
    dialog = xbmcgui.Dialog()
    
    log_file = xbmcvfs.translatePath('special://logpath/kodi.log')
    url = 'https://paste.kodi.tv/'
    
    if not xbmcvfs.exists(log_file):
        dialog.ok("Error", "Log file not found.")
        return

    if not dialog.yesno("Upload Log", "Do you want to upload the Kodi log to paste.kodi.tv?\nThis is useful for bug reporting."):
        return

    xbmc.executebuiltin('ActivateWindow(busydialognocancel)')
    try:
        f = xbmcvfs.File(log_file, 'r')
        text = f.read()
        f.close()

        text = _mask_secrets(text)
        if isinstance(text, str):
            text = text.encode('utf-8', errors='ignore')
            
        response = requests.post(f"{url}documents", data=text, timeout=10.0).json()
        xbmc.executebuiltin('Dialog.Close(busydialognocancel)')
        
        if 'key' in response:
            link = f"{url}{response['key']}"
            colored_link = f"[B][COLOR FF6AFB92]{link}[/COLOR][/B]"
            dialog.ok("Upload Successful", f"The log was successfully uploaded!\nLink: {colored_link}")
        else:
            dialog.ok("Error", "Upload failed. Check the Kodi log.")
            
    except Exception as e:
        xbmc.executebuiltin('Dialog.Close(busydialognocancel)')
        xbmc.log(f"SUBSTUDIO: Upload Log Error: {e}", xbmc.LOGERROR)
        dialog.ok("Error", f"Upload error: {str(e)}")


def show_donate_link():
    """Displays a dialog with the donation link to Ko-fi"""
    dialog = xbmcgui.Dialog()
    
    text = (
        "Support the development of the addon by buying me a coffee!\n"
        "Link: [B][COLOR FF6AFB92]https://ko-fi.com/angelitto[/COLOR][/B]\n"
        "Thank you for your support!"
    )
    
    dialog.ok("Support the Project", text)


def migrate_saved_folder():
    """Automatically migrates the old Romanian folder to the new English one."""
    try:
        addon = xbmcaddon.Addon()
        profile_path = xbmcvfs.translatePath(addon.getAddonInfo('profile'))
        
        old_folder = os.path.join(profile_path, 'Subtitrari traduse')
        new_folder = os.path.join(profile_path, 'Translated Subtitles')
        
        # Check if the old folder exists
        if xbmcvfs.exists(old_folder + os.sep):
            # Ensure the new folder exists
            if not xbmcvfs.exists(new_folder + os.sep):
                xbmcvfs.mkdirs(new_folder + os.sep)
            
            # Read files from the old folder
            dirs, files = xbmcvfs.listdir(old_folder)
            
            moved_count = 0
            for f in files:
                old_file = os.path.join(old_folder, f)
                new_file = os.path.join(new_folder, f)
                
                # Copy file to new destination
                xbmcvfs.copy(old_file, new_file)
                # Delete the old file
                xbmcvfs.delete(old_file)
                moved_count += 1
                
            # Remove the now empty old folder
            xbmcvfs.rmdir(old_folder)
            xbmc.log(f"SUBSTUDIO: Migration complete. Moved {moved_count} files to 'Translated Subtitles'.", xbmc.LOGINFO)
            
    except Exception as e:
        xbmc.log(f"SUBSTUDIO: Migration error: {str(e)}", xbmc.LOGERROR)