# -*- coding: utf-8 -*-
import xbmc, xbmcgui, xbmcvfs, xbmcaddon
import os, sys, re, json, time, hashlib
import urllib.parse, urllib.request, urllib.error
import threading

try:
    from utils import repair_mojibake
except Exception:
    def repair_mojibake(text):
        return text.lstrip('\ufeff') if isinstance(text, str) else text

# ═══════════════════════════════════════════════════════════════════
#  CONFIGURATION
# ═══════════════════════════════════════════════════════════════════
MODEL_PREFERAT = []
FIRST_BATCH_MODEL = ""
FIRST_BATCH_TIMEOUT = 300

FIRST_BATCH_SIZE  = 100
NEXT_BATCH_SIZE   = 300
PAUZA_INTRE_BATCH = 12
PAUZA_DUPA_EROARE = 15
MAX_RETRIES       = 10
API_TIMEOUT       = 300

# Active engine: "gemini", "openrouter" or "submaker" (chosen in settings by robot_selectat)
_ACTIVE_PROVIDER = "gemini"
_last_retry_after = 0.0
_last_block_reason = ""
_last_or_error_reason = ""
_last_or_error_body = ""
_or_inflight_count = 0
_or_max_tokens_cap = 16000
_or_model_meta = {}
_or_model_meta_loaded = False
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
SUBMAKER_URL = "https://submaker.elfhosted.com/api/translate-file"
SUBMAKER_SESSION_URL = "https://submaker.elfhosted.com/api/get-session/"
SUBMAKER_TIMEOUT = 600
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODELS_URL = "https://api.groq.com/openai/v1/models"
GROQ_DEFAULT_MODEL = "openai/gpt-oss-120b"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
OPENAI_MODELS_URL = "https://api.openai.com/v1/models"
OPENAI_DEFAULT_MODEL = "gpt-6-luna"
CLAUDE_URL = "https://api.anthropic.com/v1/messages"
CLAUDE_MODELS_URL = "https://api.anthropic.com/v1/models"
CLAUDE_API_VERSION = "2023-06-01"
CLAUDE_DEFAULT_MODEL = "claude-sonnet-5-5"
GROQ_TPM_LIMIT = 8000
_groq_usage = {}            # model -> [(timestamp, total_tokens)] in the last 60 s
_groq_cooldown = {}         # model -> timestamp until which the model is rate-limited
_groq_tokens_per_text = {}  # model -> observed total_tokens per subtitle line
_groq_tpm_limit = {}        # model -> TPM limit reported by Groq headers (default 8000 free)


def _engine_label():
    if _ACTIVE_PROVIDER == "openrouter":
        return "OpenRouter"
    if _ACTIVE_PROVIDER == "submaker":
        return "SubMaker"
    if _ACTIVE_PROVIDER == "groq":
        return "Groq"
    if _ACTIVE_PROVIDER == "openai":
        return "OpenAI"
    if _ACTIVE_PROVIDER == "claude":
        return "Claude"
    return "Gemini"


def _extract_submaker_tokens(raw):
    """Get the 32-character SubMaker session token from a token or Install URL."""
    tokens = []
    for piece in re.split(r'[,;\s]+', raw or ''):
        match = re.search(r'[a-fA-F0-9]{32}', piece.strip())
        if match:
            tokens.append(match.group(0).lower())
    return list(dict.fromkeys(tokens))

# ═══════════════════════════════════════════════════════════════════
#  COLORED NAME + ICON
# ═══════════════════════════════════════════════════════════════════
ADDON_NAME = '[B][COLOR FFB048B5]Sub[/COLOR][COLOR FF00BFFF]Studio[/COLOR][/B]'

def _get_addon_icon():
    try:
        return os.path.join(xbmcaddon.Addon().getAddonInfo('path'), 'icon.png')
    except Exception:
        return ''

# ═══════════════════════════════════════════════════════════════════
#  DEBUG LOGGER
# ═══════════════════════════════════════════════════════════════════
_debug_enabled = False

def _init_debug(addon):
    global _debug_enabled
    try:
        _debug_enabled = addon.getSetting('debug_logging') == 'true'
    except Exception:
        _debug_enabled = False

_SECRET_URL_RE = re.compile(r'//[^/\s]+@')
_SECRET_QUERY_RE = re.compile(
    r'(?i)([?&](?:token|key|api[_-]?key|password|pass|sig|signature|auth|expires|hdnts)=)[^&\s]+')

def _mask_secrets(msg):
    text = msg.decode('utf-8', 'ignore') if isinstance(msg, bytes) else str(msg)
    text = _SECRET_URL_RE.sub('//***:***@', text)
    return _SECRET_QUERY_RE.sub(r'\1***', text)

def _log_debug(msg):
    if _debug_enabled:
        xbmc.log(f"ROBOT DEBUG: {_mask_secrets(msg)}".replace("\x00", ""), xbmc.LOGINFO)

def _log_info(msg):
    xbmc.log(f"ROBOT: {_mask_secrets(msg)}".replace("\x00", ""), xbmc.LOGINFO)

def _log_warn(msg):
    xbmc.log(f"ROBOT: {_mask_secrets(msg)}".replace("\x00", ""), xbmc.LOGWARNING)

def _log_error(msg):
    xbmc.log(f"ROBOT ERROR: {_mask_secrets(msg)}".replace("\x00", ""), xbmc.LOGERROR)

# ═══════════════════════════════════════════════════════════════════
#  NOTIFICATION HELPER
# ═══════════════════════════════════════════════════════════════════
def _notify(msg, icon_type=xbmcgui.NOTIFICATION_INFO, duration=4000):
    xbmcgui.Dialog().notification(ADDON_NAME, msg, _get_addon_icon(), duration)


def _player_has_media():
    """
    100% PASSIVE verification — does not touch the C++ xbmc.Player() object.
    getCondVisibility is just a UI property read, always safe.
    """
    try:
        # Player.HasMedia is a safer global tag in Kodi 19/20/21
        has_media = xbmc.getCondVisibility('Player.HasMedia')
        
        # On some skins, when paused, HasVideo might return False, 
        # but Player.Paused is clearly True. 
        is_paused = xbmc.getCondVisibility('Player.Paused')
        
        if has_media or is_paused:
            return True
            
        return False
    except Exception:
        return False


# ═══════════════════════════════════════════════════════════════════
#  KEY BLACKLIST
# ═══════════════════════════════════════════════════════════════════
_blocked_keys = set()
_blocked_lock = threading.Lock()

def _is_blocked(key):
    with _blocked_lock:
        return key in _blocked_keys

def _block_key(key, reason=""):
    global _last_block_reason
    with _blocked_lock:
        _blocked_keys.add(key)
    if reason:
        _last_block_reason = reason
    _log_warn(f"Blocked key: ...{key[-4:]}" + (f" ({reason})" if reason else ""))

def _reset_blocked():
    global _blocked_keys
    with _blocked_lock:
        _blocked_keys = set()
    _log_debug("Key blacklist reset.")


# ═══════════════════════════════════════════════════════════════════
#  GEMINI KEY QUOTA + SLOW → LITE FALLBACK
# ═══════════════════════════════════════════════════════════════════
GEMINI_SLOW_FALLBACK_MODELS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-2.5-flash-lite"]
GEMINI_429_STRIKES_LIMIT = 3

_gemini_slow_fallback_enabled = False
_gemini_primary_model = ""
_gemini_fallback_models = []
_gemini_in_fallback = False
_gemini_429_strikes = {}
_gemini_exhausted_by_group = {}
_gemini_quota_path = ""
_gemini_quota_date = ""
_gemini_quota_lock = threading.RLock()


def _gemini_quota_group(model):
    """Quota group shared by Gemini models:
      - class-3 slow models (3 preview, 3.5, 3.6, 3.7) share one daily quota;
      - class-3 lite models (3.5-lite, 3.1-lite) share another quota;
      - 2.5-lite has its own quota;
      - Helium is kept as a separate group until its sharing is confirmed.
    """
    name = str(model or '').strip().lower()
    if name == "gemini-helium":
        return "gemini-helium"
    if name.startswith("gemini-3"):
        return "gemini3-lite" if "lite" in name else "gemini3-slow"
    if name.startswith("gemini-2.5"):
        return "gemini25"
    return name or "unknown"


def _gemini_key_fp(key):
    try:
        return hashlib.sha256(str(key).encode('utf-8')).hexdigest()[:16]
    except Exception:
        return str(key)[-4:]


def _reset_gemini_quota_state():
    global _gemini_slow_fallback_enabled, _gemini_primary_model
    global _gemini_fallback_models, _gemini_in_fallback, _gemini_429_strikes
    global _gemini_exhausted_by_group, _gemini_quota_path, _gemini_quota_date
    with _gemini_quota_lock:
        _gemini_slow_fallback_enabled = False
        _gemini_primary_model = ""
        _gemini_fallback_models = []
        _gemini_in_fallback = False
        _gemini_429_strikes = {}
        _gemini_exhausted_by_group = {}
        _gemini_quota_path = ""
        _gemini_quota_date = ""


def _save_gemini_quota_state_locked():
    """Persist today's 429 strikes/exhausted keys per quota group (fingerprints
    only). Lock must be held."""
    if not _gemini_quota_path:
        return
    try:
        strikes_out = {}
        for (group, key), count in _gemini_429_strikes.items():
            if count > 0:
                strikes_out.setdefault(group, {})[_gemini_key_fp(key)] = int(count)
        data = {
            'date': _gemini_quota_date or time.strftime('%Y-%m-%d'),
            'strikes': strikes_out,
            'exhausted': {
                group: sorted({_gemini_key_fp(k) for k in keys})
                for group, keys in _gemini_exhausted_by_group.items() if keys
            },
        }
        tmp = _gemini_quota_path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, _gemini_quota_path)
    except Exception as exc:
        _log_warn(f"Could not save Gemini quota state: {exc}")


def _init_gemini_quota_state(primary_model, fallback_models, all_keys, profile_path):
    """Enable slow→lite quota fallback and load today's exhausted keys."""
    global _gemini_slow_fallback_enabled, _gemini_primary_model
    global _gemini_fallback_models, _gemini_in_fallback, _gemini_429_strikes
    global _gemini_exhausted_by_group, _gemini_quota_path, _gemini_quota_date
    _reset_gemini_quota_state()
    if not primary_model:
        return
    date = time.strftime('%Y-%m-%d')
    with _gemini_quota_lock:
        _gemini_slow_fallback_enabled = True
        _gemini_primary_model = primary_model
        _gemini_fallback_models = list(fallback_models or [])
        _gemini_in_fallback = False
        _gemini_quota_path = os.path.join(profile_path, 'gemini_quota_exhausted.json') if profile_path else ''
        _gemini_quota_date = date

    stored = {}
    if _gemini_quota_path:
        try:
            if os.path.exists(_gemini_quota_path):
                with open(_gemini_quota_path, 'r', encoding='utf-8') as fh:
                    data = json.load(fh)
                if isinstance(data, dict) and data.get('date') == date:
                    stored = data
        except Exception as exc:
            _log_warn(f"Could not read Gemini quota state: {exc}")

    fp_to_key = {_gemini_key_fp(k): k for k in all_keys}
    exhausted = {}
    stored_exhausted = stored.get('exhausted') if isinstance(stored, dict) else None
    if isinstance(stored_exhausted, dict):
        for stored_name, fps in stored_exhausted.items():
            group = _gemini_quota_group(stored_name)
            keys = {fp_to_key[fp] for fp in (fps or []) if fp in fp_to_key}
            if keys:
                exhausted.setdefault(group, set()).update(keys)
    strikes = {}
    stored_strikes = stored.get('strikes') if isinstance(stored, dict) else None
    if isinstance(stored_strikes, dict):
        for stored_name, by_fp in stored_strikes.items():
            if not isinstance(by_fp, dict):
                continue
            group = _gemini_quota_group(stored_name)
            for fp, count in by_fp.items():
                if fp in fp_to_key:
                    try:
                        current = strikes.get((group, fp_to_key[fp]), 0)
                        strikes[(group, fp_to_key[fp])] = max(current, int(count))
                    except Exception:
                        pass
    with _gemini_quota_lock:
        _gemini_exhausted_by_group = exhausted
        _gemini_429_strikes = strikes
    loaded = sum(len(keys) for keys in exhausted.values())
    if loaded or strikes:
        _log_info(f"Gemini quota state for {date}: {loaded} key/quota-group pair(s) exhausted, "
                  f"{len(strikes)} strike counter(s) loaded")
    _log_info(f"Gemini quota fallback enabled: {primary_model} "
              f"[group {_gemini_quota_group(primary_model)}] → "
              f"{' → '.join(_gemini_fallback_models)} "
              f"(key marked exhausted after {GEMINI_429_STRIKES_LIMIT} 429s in a day, "
              f"shared per quota group)")


def _gemini_key_exhausted(model, key):
    group = _gemini_quota_group(model)
    with _gemini_quota_lock:
        return key in _gemini_exhausted_by_group.get(group, set())


def _gemini_record_success(model, key):
    """A successful call clears the 429 strikes of this key for the model's
    quota group (e.g. success on 3.1-lite resets the shared 3.5/3.1-lite
    strikes, but never the class-3 slow or Helium strikes)."""
    group = _gemini_quota_group(model)
    with _gemini_quota_lock:
        removed = _gemini_429_strikes.pop((group, key), None)
        if removed:
            _log_debug(f"Gemini key ...{key[-4:]} succeeded on {model} (group {group}); "
                       f"429 strike counter reset (was {removed})")
            _save_gemini_quota_state_locked()


def _gemini_record_429(model, key):
    """Count a 429 for this key in the model's quota group across the whole day
    (persisted); a success on any model of the same group resets the counter.
    After N 429s in a day the key is considered exhausted for the whole group
    today and skipped until tomorrow."""
    group = _gemini_quota_group(model)
    with _gemini_quota_lock:
        count = _gemini_429_strikes.get((group, key), 0) + 1
        _gemini_429_strikes[(group, key)] = count
        if count < GEMINI_429_STRIKES_LIMIT:
            _log_warn(f"Gemini 429 on {model} [group {group}] ...{key[-4:]} "
                      f"({count}/{GEMINI_429_STRIKES_LIMIT} today, trying next key/model)")
        else:
            exhausted = _gemini_exhausted_by_group.setdefault(group, set())
            if key not in exhausted:
                exhausted.add(key)
            _log_warn(f"Gemini key ...{key[-4:]} exhausted on group {group} "
                      f"(from {model}) after {count} 429s today — skipped for the rest of "
                      f"{_gemini_quota_date}")
        _save_gemini_quota_state_locked()
        return count >= GEMINI_429_STRIKES_LIMIT


def _activate_lite_fallback_if_exhausted(all_keys):
    """Switch from the slow model to the lite chain only when every usable API
    key has been 429-exhausted on the slow model's quota group."""
    global _gemini_in_fallback
    with _gemini_quota_lock:
        if not _gemini_slow_fallback_enabled or _gemini_in_fallback:
            return False
        usable = [k for k in all_keys if not _is_blocked(k)]
        if not usable:
            return False
        primary = _gemini_primary_model
        primary_group = _gemini_quota_group(primary)
        exhausted = _gemini_exhausted_by_group.get(primary_group, set())
        if any(k not in exhausted for k in usable):
            return False
        _gemini_in_fallback = True
        fallback = list(_gemini_fallback_models)
    _log_warn(f"Gemini quota: all {len(usable)} usable key(s) are exhausted on "
              f"{primary} [group {primary_group}]; switching to "
              f"{' → '.join(fallback)} (keys restart from key 1)")
    return True


def _gemini_quota_fully_exhausted(all_keys):
    """True when no usable key has quota left on slow OR any lite fallback quota group."""
    with _gemini_quota_lock:
        if not _gemini_slow_fallback_enabled:
            return False
        usable = [k for k in all_keys if not _is_blocked(k)]
        if not usable:
            return False
        groups = []
        for model in [_gemini_primary_model] + list(_gemini_fallback_models):
            group = _gemini_quota_group(model)
            if group not in groups:
                groups.append(group)
        for group in groups:
            exhausted = _gemini_exhausted_by_group.get(group, set())
            if any(k not in exhausted for k in usable):
                return False
        return True


# ═══════════════════════════════════════════════════════════════════
#  SRT PARSING
# ═══════════════════════════════════════════════════════════════════
def parse_srt(content, keep_empty=False):
    if isinstance(content, bytes):
        content = content.decode('utf-8-sig', errors='replace')

    content = repair_mojibake(content)
    content = content.replace('\r\n', '\n').replace('\r', '\n').replace('\x00', '')
    if content.startswith('\ufeff'):
        content = content[1:]
    content = content.strip() + '\n\n'

    pattern = re.compile(
        r'(\d+)\n'
        r'(\d{2}:\d{2}:\d{2},\d{3}\s*-->\s*\d{2}:\d{2}:\d{2},\d{3})\n'
        r'(.*?)(?=\n\n)',
        re.DOTALL,
    )

    blocks = []
    for bid, timing, text in pattern.findall(content):
        # FIX: Permanently remove ASS formatting/alignment tags (e.g., {\an8}, {\pos...})
        text = re.sub(r'\{.*?\}', '', text)
        
        text = text.strip()
        if text or keep_empty:
            blocks.append((bid.strip(), timing.strip(), text))

    _log_debug(f"parse_srt: {len(blocks)} blocks parsed")
    return blocks


# ═══════════════════════════════════════════════════════════════════
#  UNIVERSAL PROFESSIONAL PROMPT
# ═══════════════════════════════════════════════════════════════════
def _build_prompt(target_lang, num_texts, json_object=False):
    """
    Builds the translation prompt adapted for the target language.
    Universal — works for any language.
    """

    LANG_SPECIFIC = {
        'ro': {
            'name': 'Romanian',
            'diacritics': 'Use all Romanian diacritics correctly: ă, â, î, ș, ț.',
            'style': (
                '- Adapt profanity to strong but non-vulgar Romanian expressions.\n'
                '- "marry me" → "căsătorește-te cu mine"\n'
                '- "babe/honey" → "iubire", "dragoste", "iubi"\n'
                '- "baby" → "puiule"\n'
                '- "Oh my God" → "Doamne Dumnezeule"\n'
                '- "my treat" → "fac eu cinste"\n'
                '- "lakh" = sută de mii, "crore" = zece milioane\n'
                '- "But" (conjunction) → "Dar" — NEVER leave "But" untranslated at sentence start\n'
                '- Convert imperial units to metric for Romanian audiences:\n'
                '  "square feet" → "metri pătrați" (1 sq ft ≈ 0.093 m²)\n'
                '  "feet" → "metri" (1 ft ≈ 0.30 m)\n'
                '  "miles" → "kilometri" (1 milă ≈ 1.6 km)\n'
                '  "pounds" → "kilograme" (1 lb ≈ 0.45 kg)\n'
                '  "Fahrenheit" → "Celsius" (formula: (F−32)×5/9)\n'
                '- Romanian number format: use "." for thousands — 130,000 → 130.000\n'
            ),
        },
        'es': {
            'name': 'Spanish',
            'diacritics': 'Use all Spanish accents and punctuation correctly: á, é, í, ó, ú, ñ, ü, ¿, ¡.',
            'style': (
                '- Use natural Latin American/Castilian Spanish as appropriate.\n'
                '- Adapt profanity to culturally appropriate expressions.\n'
                '- "Oh my God" → "Dios mío"\n'
                '- Use voseo or tuteo consistently based on context.\n'
            ),
        },
        'fr': {
            'name': 'French',
            'diacritics': 'Use all French accents correctly: é, è, ê, ë, à, â, ù, û, ô, î, ï, ç, œ, æ.',
            'style': (
                '- Use natural, modern spoken French.\n'
                '- Adapt profanity to culturally appropriate expressions.\n'
                '- "Oh my God" → "Mon Dieu"\n'
                '- Use appropriate vouvoiement/tutoiement based on context.\n'
            ),
        },
        'de': {
            'name': 'German',
            'diacritics': 'Use all German special characters correctly: ä, ö, ü, ß.',
            'style': (
                '- Use natural, modern spoken German.\n'
                '- Adapt profanity to culturally appropriate expressions.\n'
                '- Use appropriate Sie/du based on context.\n'
            ),
        },
        'it': {
            'name': 'Italian',
            'diacritics': 'Use all Italian accents correctly: à, è, é, ì, ò, ù.',
            'style': (
                '- Use natural, modern spoken Italian.\n'
                '- Adapt profanity to culturally appropriate expressions.\n'
                '- "Oh my God" → "Dio mio"\n'
            ),
        },
        'pt': {
            'name': 'Portuguese',
            'diacritics': 'Use all Portuguese accents correctly: á, â, ã, à, é, ê, í, ó, ô, õ, ú, ç.',
            'style': (
                '- Use natural Brazilian/European Portuguese as appropriate.\n'
                '- Adapt profanity to culturally appropriate expressions.\n'
            ),
        },
        'hu': {
            'name': 'Hungarian',
            'diacritics': 'Use all Hungarian accents correctly: á, é, í, ó, ö, ő, ú, ü, ű.',
            'style': '- Use natural, modern spoken Hungarian.\n',
        },
        'ru': {
            'name': 'Russian',
            'diacritics': 'Use correct Russian Cyrillic characters.',
            'style': (
                '- Use natural, modern spoken Russian.\n'
                '- Adapt profanity to culturally appropriate expressions.\n'
                '- Use appropriate ты/вы based on context.\n'
            ),
        },
        'tr': {
            'name': 'Turkish',
            'diacritics': 'Use all Turkish special characters correctly: ç, ğ, ı, İ, ö, ş, ü.',
            'style': '- Use natural, modern spoken Turkish.\n',
        },
        'bg': {
            'name': 'Bulgarian',
            'diacritics': 'Use correct Bulgarian Cyrillic characters.',
            'style': '- Use natural, modern spoken Bulgarian.\n',
        },
        'el': {
            'name': 'Greek',
            'diacritics': 'Use correct Greek characters with proper accents (tonos).',
            'style': '- Use natural, modern spoken Greek (Demotic).\n',
        },
        'pl': {
            'name': 'Polish',
            'diacritics': 'Use all Polish diacritics correctly: ą, ć, ę, ł, ń, ó, ś, ź, ż.',
            'style': '- Use natural, modern spoken Polish.\n',
        },
        'cs': {
            'name': 'Czech',
            'diacritics': 'Use all Czech diacritics correctly: á, č, ď, é, ě, í, ň, ó, ř, š, ť, ú, ů, ý, ž.',
            'style': '- Use natural, modern spoken Czech.\n',
        },
        'nl': {
            'name': 'Dutch',
            'diacritics': 'Use correct Dutch spelling.',
            'style': '- Use natural, modern spoken Dutch.\n',
        },
        'id': {
            'name': 'Indonesian',
            'diacritics': 'Use correct Indonesian characters (including accents for loanwords where appropriate).',
            'style': '- Use natural, modern spoken Indonesian (Bahasa Indonesia).\n',
        },
        'ar': {
            'name': 'Arabic',
            'diacritics': 'Use correct Arabic script. Add harakat (diacritics) only where needed for clarity, do not over-mark.',
            'style': (
                '- Use natural, modern Modern Standard Arabic (MSA / al-fusha) as used in professional film subtitles.\n'
                '- "Oh my God" → "يا إلهي"\n'
                '- "babe/honey" → "حبيبي"\n'
                '- "marry me" → "تزوجني"\n'
                '- "my treat" → "أنا أدعوك"\n'
                '- Keep Western numerals (0-9) for numbers, times, and amounts.\n'
                '- Follow Arabic typography rules for dialogue dashes and punctuation placement.\n'
            ),
        },
        'en': {
            'name': 'English',
            'diacritics': '',
            'style': '- Use natural, modern American/British English.\n',
        },
    }

    lang_info = LANG_SPECIFIC.get(target_lang, {
        'name': target_lang.upper(),
        'diacritics': f'Use correct {target_lang.upper()} characters and diacritics.',
        'style': f'- Use natural, modern spoken {target_lang.upper()}.\n',
    })

    lang_name = lang_info['name']
    diacritics_rule = lang_info.get('diacritics', '')
    style_rules = lang_info.get('style', '')

    if json_object:
        format_rules = (
            "- Return ONLY a valid JSON object. No markdown, no code fences.\n"
            "- Format strictly as: {\"items\": [{\"index\": \"ID\", \"text\": \"translated text\"}]}\n"
            "- Example: {\"items\": [{\"index\": \"1\", \"text\": \"Hello\"}, {\"index\": \"2\", \"text\": \"How are you?\"}]}\n"
            f"- You MUST return exactly {num_texts} items in the items array."
        )
    else:
        format_rules = (
            "- Return ONLY a valid JSON array of objects. No markdown, no code fences.\n"
            "- Format strictly as: [{\"index\": \"ID\", \"text\": \"translated text\"}]\n"
            "- Example: [{\"index\": \"1\", \"text\": \"Hello\"}, {\"index\": \"2\", \"text\": \"How are you?\"}]\n"
            f"- You MUST return exactly {num_texts} items in the array."
        )
    prompt = f"""**MISSION:**
You are a world-class expert in video subtitle localization and cultural adaptation.
Translate ALL subtitle texts below into natural, modern, impactful {lang_name}.

**OUTPUT FORMAT (CRITICAL):**
{format_rules}

**MULTILINGUAL SOURCE HANDLING:**
- The source text may be in ANY language (English, Arabic, French, etc.).
- Identify the source language and translate accurately into {lang_name}.
- Preserve the original meaning 100%.
- EVERY text item MUST be translated into {lang_name}. Leaving ANY text in the source language is STRICTLY FORBIDDEN.
- Even if you are unsure, always produce a {lang_name} translation. NEVER copy the source text as the output.

**STYLE AND TONE ({lang_name.upper()}):**
- Sound natural, as if spoken by a talented actor in a contemporary {lang_name} film.
- Use modern, spoken {lang_name} — avoid rigid, literal translations.
- Adapt idioms and expressions to culturally equivalent {lang_name} ones.
- Adapt profanity to strong but appropriate {lang_name} expressions (not literal).
{style_rules}
**FORMATTING RULES (STRICT):**
- Each line must NOT exceed 43 characters.
- If translation exceeds 43 chars, split logically across two lines with \\n.
- If still too long, rephrase for brevity.
- Dialogue lines starting with "-" must be followed by space + capital letter.
- When a sentence is split across lines, the second line starts lowercase (unless proper noun).
- NEVER output more than 2 text lines per subtitle block. If original has 3+ lines, merge them into max 2 lines.
{f'- {diacritics_rule}' if diacritics_rule else ''}
- Final output must be grammatically flawless.

**INTERJECTION CLEANUP (REMOVE COMPLETELY):**
Remove these filler sounds/interjections from the translated text entirely.
Do NOT leave empty lines — just remove them from the text:
Aaah, Aah, Ah, Ahem, Ahh, Argh, Aw, Aww, Eh, Ehm, Er, Erm, Err,
Gah, Ha, Heh, Hm, Hmm, Hmmm, Hmph, Huh, Mm, Mmm, Mhm, Oh, Ohh,
Ooh, Oops, Ouch, Ow, Pff, Pfft, Phew, Psst, Sh, Shh, Shhh,
Ugh, Uh, Uhh, Uhm, Um, Umm, Whew, Whoa, Wow, Yikes.

**CRITICAL ANTI-UNTRANSLATED RULE:**
- ALL text items in the batch MUST be translated into {lang_name}. No exceptions.
- It is ABSOLUTELY FORBIDDEN to output the original source text unchanged as the translated value.
- EVERY sentence, phrase, and expression must appear in {lang_name} in the output.
- Only proper names, internationally recognized abbreviations, and loan words already used in {lang_name} may remain in their original form.
- When in doubt: TRANSLATE. Never leave source language text in the output.
- BAD EXAMPLE: orig: "But fortunately," → bad: "But fortunately," or "But din fericire,"
- GOOD EXAMPLE: orig: "But fortunately," → good: "Dar din fericire,"

**CRITICAL ANTI-SHIFTING RULES (READ CAREFULLY):**
- You are translating TIMED subtitle blocks. 
- Text from input index X MUST remain in output index X. NEVER move words to neighboring indices!
- If a single sentence is broken across two indices, translate the broken parts EXACTLY where they are. Do NOT combine them.
- BAD EXAMPLE (Shifting text - DO NOT DO THIS):
  Input: [{{"index": "5", "text": "I am a man,"}}, {{"index": "6", "text": "a very good man."}}]
  Bad Output: [{{"index": "5", "text": "I am a man, a very good man."}}, {{"index": "6", "text": "(nothing)"}}]
- GOOD EXAMPLE (Strict 1-to-1 Mapping):
  Good Output: [{{"index": "5", "text": "I am a man,"}}, {{"index": "6", "text": "a very good man."}}]

**CONTENT RULES:**
- MULTI-LINE BLOCKS: Translate ALL lines of a block as ONE unit under the SAME index.
- Translate ALL content including aggressive language — do NOT censor or block.
- Preserve names, places, and technical terms as-is.
- If source text is "(nothing)" or empty, output "(nothing)" exactly.
"""
    return prompt


# ═══════════════════════════════════════════════════════════════════
#  GEMINI API CALL (Adapted for Kodi, emulates google.genai)
# ═══════════════════════════════════════════════════════════════════
def translate_gemini(texts_dict, target_lang, api_key, model_name, timeout=API_TIMEOUT, thinking_level=None, temperature=None):
    # All current models (including gemini-3-flash-preview and gemini-helium) work on v1beta.
    api_version = "v1beta"
    url = (
        f"https://generativelanguage.googleapis.com/{api_version}/models/"
        f"{model_name}:generateContent?key={api_key}"
    )

    prompt = _build_prompt(target_lang, len(texts_dict))
    json_input = [{"index": str(k), "text": v} for k, v in texts_dict.items()]

    generation_config = {
        "temperature": temperature if temperature is not None else 0.9,
        "response_mime_type": "application/json",
        "responseSchema": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "index": {"type": "STRING"},
                    "text": {"type": "STRING"}
                },
                "required": ["index", "text"]
            }
        }
    }

    # Add thinkingLevel for all models that support thinking_level (Gemini 3.x/4.x + Helium)
    model_name_l = model_name.lower()
    supports_thinking_level = model_name_l.startswith(("gemini-3", "gemini-4")) or model_name_l == "gemini-helium"
    if supports_thinking_level and thinking_level:
        level = str(thinking_level).lower()
        if level == "xhigh" and model_name_l != "gemini-helium":
            level = "high"
        generation_config["thinkingConfig"] = {
            "thinkingLevel": level.upper()
        }

    payload = {
        "contents": [{
            "parts": [{
                "text": prompt + "\n\n" + json.dumps(json_input, ensure_ascii=False)
            }]
        }],
        "generationConfig": generation_config,
        "safetySettings": [
            {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_CIVIC_INTEGRITY", "threshold": "BLOCK_NONE"},
        ],
    }

    _log_debug(f"API call: model={model_name} ({api_version}), key=...{api_key[-4:]}, "
               f"{len(texts_dict)} texts, language={target_lang}, timeout={timeout}s")

    result_container = {'response': None, 'error': None, 'code': 0}
    request_start = time.time()

    def _do_request():
        try:
            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            req = urllib.request.Request(
                url, data=body,
                headers={'Content-Type': 'application/json; charset=utf-8'},
                method='POST',
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode('utf-8')
                result_container['response'] = raw
        except urllib.error.HTTPError as e:
            result_container['code'] = e.code
            try: result_container['error'] = e.read().decode('utf-8', errors='replace')[:300]
            except Exception: result_container['error'] = str(e)
        except Exception as e: 
            result_container['error'] = f"{type(e).__name__}: {e}"

    req_thread = threading.Thread(target=_do_request, daemon=True)
    req_thread.start()

    while req_thread.is_alive():
        req_thread.join(timeout=1.0)
        if not _player_has_media(): return None, -1

    # CLEAR ERROR DISPLAY IN LOG (If Google gives an HTTP code, like 400, 404, 500)
    if result_container['code'] > 0: 
        _log_error(f"HTTP Error {result_container['code']} from API: {result_container['error']}")
        return None, result_container['code']
    
    # CLEAR ERROR DISPLAY IN LOG (If timeout occurred or connection dropped)
    if not result_container['response']: 
        if result_container['error']:
            _log_error(f"Connection/Timeout Error: {result_container['error']}")
        else:
            _log_error("Timeout expired or response was completely empty.")
        return None, 0

    raw = result_container['response']
    try: res_data = json.loads(raw)
    except json.JSONDecodeError: return None, 0

    if 'error' in res_data: return None, res_data['error'].get('code', 0)
    
    candidates = res_data.get('candidates', [])
    if not candidates: return None, 0
    if candidates[0].get('finishReason', '') == 'SAFETY': return None, 0

    try: text_r = candidates[0]['content']['parts'][0]['text']
    except (KeyError, IndexError, TypeError): return None, 0
    if not text_r: return None, 0

    # CRITICAL FIX FOR "Error 0": New models sometimes add "```json" to the response.
    text_r = text_r.strip()
    if text_r.startswith("```"):
        text_r = re.sub(r"^```(?:json)?\n|\n```$", "", text_r).strip()

    try:
        parsed_array = json.loads(text_r)
        result_dict = {str(item['index']): str(item['text']) for item in parsed_array if 'index' in item and 'text' in item}
        return result_dict, 0
    except Exception as e:
        _log_error(f"JSON Parse Error: {e}")
        return None, 0


# ═══════════════════════════════════════════════════════════════════
#  OPENROUTER API CALL (OpenAI-compatible chat/completions)
# ═══════════════════════════════════════════════════════════════════
def _extract_json_payload(raw_text):
    text = re.sub(r'(?s)<think>.*?</think>', '', raw_text or '').strip()
    if text.startswith('```'):
        text = re.sub(r'^```[a-zA-Z0-9]*\s*', '', text)
        text = re.sub(r'\s*```\s*$', '', text).strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        pass
    for open_ch, close_ch in (('[', ']'), ('{', '}')):
        start = text.find(open_ch)
        end = text.rfind(close_ch)
        if start != -1 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except Exception:
                continue
    return None


def _translation_dict_from_json(payload):
    items = None
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        for key in ('items', 'lines', 'translations', 'results', 'data', 'subtitles'):
            value = payload.get(key)
            if isinstance(value, list):
                items = value
                break
        if items is None:
            mapped = {}
            for key, value in payload.items():
                if isinstance(value, str):
                    mapped[str(key)] = value
                elif isinstance(value, dict) and 'text' in value:
                    mapped[str(key)] = str(value.get('text'))
            if mapped:
                return mapped
    if not isinstance(items, list):
        return None
    result = {}
    for item in items:
        if isinstance(item, str):
            m = re.match(r'^\s*(\d+)[.)]\s+(.*)$', item, re.DOTALL)
            if m:
                result[str(int(m.group(1)))] = m.group(2).strip()
            continue
        if not isinstance(item, dict):
            continue
        idx = item.get('index', item.get('id', item.get('n')))
        text = item.get('text', item.get('t'))
        if idx is not None and text is not None:
            result[str(idx)] = str(text)
    return result if result else None


def _groq_estimate_tokens(n_texts, model):
    tpt = _groq_tokens_per_text.get(model, 60.0)
    return int(max(1200.0, tpt * max(1, n_texts) + 400.0))


def _groq_wait_seconds(model, est_tokens):
    """Seconds to wait before the next request on this model (TPM window + 429 cooldown)."""
    now = time.time()
    lst = [e for e in _groq_usage.get(model, []) if now - e[0] < 60.0]
    _groq_usage[model] = lst
    used = sum(e[1] for e in lst)
    wait = max(0.0, _groq_cooldown.get(model, 0.0) - now)
    limit = _groq_tpm_limit.get(model, GROQ_TPM_LIMIT)
    if used + est_tokens > limit:
        need = used + est_tokens - limit
        freed = 0
        for ts, tok in lst:
            freed += tok
            if freed >= need:
                wait = max(wait, (ts + 60.0) - now + 0.5)
                break
        else:
            wait = max(wait, 60.0)
    return wait


def _groq_record_usage(model, total_tokens, n_texts):
    try:
        tok = int(total_tokens or 0)
    except Exception:
        tok = 0
    if tok <= 0:
        return
    _groq_usage.setdefault(model, []).append((time.time(), tok))
    if n_texts > 0:
        _groq_tokens_per_text[model] = float(tok) / float(n_texts)


def translate_groq(texts_dict, target_lang, api_key, model_name=None, timeout=API_TIMEOUT):
    """Groq (OpenAI-compatible) like Nuvio: gpt-oss-120b, reasoning_effort low, JSON object reply."""
    model = model_name or GROQ_DEFAULT_MODEL
    prompt = _build_prompt(target_lang, len(texts_dict), json_object=True)
    json_input = [{"index": str(k), "text": v} for k, v in texts_dict.items()]
    model_l = str(model or '').lower()
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": json.dumps(json_input, ensure_ascii=False)},
        ],
        "response_format": {"type": "json_object"},
    }
    if 'gpt-oss' in model_l:
        payload["reasoning_effort"] = "low"   # gpt-oss defaults to medium; low saves thinking tokens
    elif 'qwen' in model_l:
        payload["reasoning_effort"] = "none"  # qwen defaults to none; keep it off
    headers = {
        'Authorization': f'Bearer {api_key}',
        'Content-Type': 'application/json; charset=utf-8',
        'Accept': 'application/json',
        # Groq is behind Cloudflare: the default "Python-urllib" User-Agent gets 403 (error 1010)
        'User-Agent': 'SubStudio/1.0',
    }
    est_tokens = _groq_estimate_tokens(len(texts_dict), model)
    wait = _groq_wait_seconds(model, est_tokens)
    if wait > 0.5:
        _log_info(f"Groq pacing: waiting {int(wait + 0.999)}s for {model} "
                  f"(TPM {GROQ_TPM_LIMIT}, est={est_tokens})")
        deadline = time.time() + wait
        while time.time() < deadline:
            if not _player_has_media():
                return None, -1
            time.sleep(0.5)
    _log_debug(f"Groq API call: model={model}, key=...{api_key[-4:]}, "
               f"{len(texts_dict)} texts, est_tokens={est_tokens}, language={target_lang}, timeout={timeout}s")

    result_container = {'response': None, 'error': None, 'code': 0, 'retry_after': 0.0, 'tpm_limit': 0}

    def _read_headers(hdrs):
        try:
            lim = hdrs.get('x-ratelimit-limit-tokens') if hdrs else None
            if lim:
                result_container['tpm_limit'] = int(float(lim))
        except Exception:
            pass

    def _do_request():
        try:
            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            req = urllib.request.Request(GROQ_URL, data=body, headers=headers, method='POST')
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                _read_headers(getattr(resp, 'headers', None))
                result_container['response'] = resp.read().decode('utf-8')
        except urllib.error.HTTPError as e:
            result_container['code'] = e.code
            _read_headers(getattr(e, 'headers', None))
            try:
                ra = e.headers.get('Retry-After') if getattr(e, 'headers', None) else None
                result_container['retry_after'] = float(ra) if ra else 0.0
            except Exception:
                result_container['retry_after'] = 0.0
            try:
                result_container['error'] = e.read().decode('utf-8', errors='replace')[:500]
            except Exception:
                result_container['error'] = str(e)
        except Exception as e:
            result_container['error'] = f"{type(e).__name__}: {e}"

    req_thread = threading.Thread(target=_do_request, daemon=True)
    req_thread.start()
    while req_thread.is_alive():
        req_thread.join(timeout=1.0)
        if not _player_has_media():
            return None, -1

    global _last_retry_after
    _last_retry_after = 0.0
    if result_container.get('tpm_limit'):
        _groq_tpm_limit[model] = result_container['tpm_limit']
    if result_container['code'] > 0:
        if result_container['code'] == 429:
            ra = result_container['retry_after']
            _last_retry_after = ra
            cool = min(max(ra if ra else 10.0, 2.0), 120.0)
            _groq_cooldown[model] = time.time() + cool
            _log_warn(f"Groq 429 on {model}: cooldown {int(cool)}s")
        _log_error(f"HTTP Error {result_container['code']} from Groq API: {result_container['error']}")
        return None, result_container['code']
    if not result_container['response']:
        if result_container['error']:
            _log_error(f"Groq connection/timeout error: {result_container['error']}")
        else:
            _log_error("Groq timeout expired or response was completely empty.")
        return None, 0

    try:
        res_data = json.loads(result_container['response'])
    except Exception:
        return None, 0

    if isinstance(res_data, dict) and res_data.get('error'):
        err = res_data['error']
        code = 0
        try:
            code = int(err.get('code', 0)) if isinstance(err, dict) else 0
        except Exception:
            code = 0
        _log_error(f"Groq API error: {str(err)[:300]}")
        return None, code

    finish_reason = None
    usage = {}
    try:
        choice = res_data['choices'][0]
        finish_reason = choice.get('finish_reason')
        usage = res_data.get('usage') or {}
        message = choice.get('message') or {}
        content = message.get('content')
        if isinstance(content, list):
            content = ''.join(str(part.get('text', '')) for part in content if isinstance(part, dict))
    except Exception:
        return None, 0
    _groq_record_usage(model, usage.get('total_tokens'), len(texts_dict))
    if finish_reason == 'length':
        c = content or ''
        _log_warn(f"Groq response TRUNCATED (finish_reason=length, model={model}, usage={usage}) "
                  f"content_len={len(c)} head={c[:200]!r} tail={c[-150:]!r}")
        return None, "TRUNCATED"
    if not content:
        _log_warn(f"Groq returned empty content (finish_reason={finish_reason}, model={model}, usage={usage})")
        return None, 0

    parsed_json = _extract_json_payload(content)
    result = _translation_dict_from_json(parsed_json) if parsed_json is not None else None
    if not result:
        _log_error(f"Groq JSON Parse Error or empty translation (finish_reason={finish_reason}, usage={usage}). "
                   f"head={content[:160]!r} tail={content[-100:]!r}")
        return None, 0
    _log_debug(f"Groq usage: {usage} finish_reason={finish_reason}")
    return result, 0


def _load_openrouter_model_meta():
    """Fetch OpenRouter model metadata (reasoning capabilities) once per process."""
    global _or_model_meta, _or_model_meta_loaded
    if _or_model_meta_loaded:
        return _or_model_meta
    _or_model_meta_loaded = True
    try:
        req = urllib.request.Request("https://openrouter.ai/api/v1/models")
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode('utf-8', errors='replace'))
        items = data.get('data', []) if isinstance(data, dict) else []
        for m in items:
            if isinstance(m, dict) and m.get('id'):
                _or_model_meta[str(m['id'])] = {
                    'reasoning': m.get('reasoning'),
                    'supported_parameters': m.get('supported_parameters') or [],
                }
        _log_debug(f"OpenRouter model metadata loaded: {len(_or_model_meta)} models")
    except Exception as exc:
        _log_debug(f"OpenRouter model metadata fetch failed: {exc}")
    return _or_model_meta


def _openrouter_reasoning_config(model_name, force_minimal=False):
    """Pick the reasoning effort for a model.

    Reasoning models spend max_tokens on thinking first (completion_tokens_details.reasoning_tokens),
    so a free reasoning model can hit finish_reason=length with no answer at all. Disable reasoning
    where the model allows it; cap it to the lowest effort where reasoning is mandatory.
    """
    entry = _load_openrouter_model_meta().get(model_name)
    meta = entry.get('reasoning') if isinstance(entry, dict) else None
    if meta is None:
        return {'effort': 'minimal'} if force_minimal else None
    if not isinstance(meta, dict):
        return {'effort': 'minimal'} if force_minimal else None
    mandatory = bool(meta.get('mandatory'))
    efforts = meta.get('supported_efforts')
    if mandatory:
        if isinstance(efforts, list) and efforts:
            for cand in ('minimal', 'low', 'medium', 'high'):
                if cand in efforts:
                    return {'effort': cand}
            return None
        return {'effort': 'minimal'}
    if isinstance(efforts, list) and efforts and 'none' not in efforts:
        return None
    return {'effort': 'none'}


def _openrouter_supports_param(model_name, param):
    """True if the model accepts this request parameter (per OpenRouter /models metadata).

    With provider.require_parameters=True, sending even one unsupported parameter (e.g. temperature
    to openai/gpt-6-luna) filters out every endpoint -> HTTP 404 "No endpoints found that can handle
    the requested parameters". Unknown models keep the old behaviour (send it).
    """
    entry = _load_openrouter_model_meta().get(model_name)
    if not isinstance(entry, dict):
        return True
    params = entry.get('supported_parameters')
    if not isinstance(params, list) or not params:
        return True
    return param in params


def _openrouter_provider_for(model_name):
    """The provider Nuvio pins for each tested model (None for custom models)."""
    m = str(model_name or '').strip().lower()
    if m in ('openai/gpt-6-luna', 'openai/gpt-6.1-terra'):
        return 'openai'
    if m in ('google/gemini-3.1-flash-lite', 'google/gemini-3.6-flash'):
        return 'google-ai-studio'
    return None


def translate_openrouter(texts_dict, target_lang, api_key, model_name, timeout=API_TIMEOUT, thinking_level=None, temperature=None, reasoning_override=None):
    global _last_or_error_body
    _last_or_error_body = ''
    prompt = _build_prompt(target_lang, len(texts_dict), json_object=True)
    json_input = [{"index": str(k), "text": v} for k, v in texts_dict.items()]
    # Size the output budget to the batch: OpenRouter reserves credits for max_tokens
    # while the request is in flight, and a fixed 16000 both over-reserves credit and
    # still truncates 300-line batches (finish_reason=length -> broken JSON).
    total_chars = sum(len(str(v)) for v in texts_dict.values())
    est_tokens = int(total_chars / 2.5) + len(texts_dict) * 12 + 256
    model_l = str(model_name or '').lower()
    if reasoning_override is not None:
        reasoning_cfg = reasoning_override
    elif model_l in ('openai/gpt-6-luna', 'openai/gpt-6.1-terra'):
        reasoning_cfg = {'effort': 'low'}   # Nuvio: only Luna/Terra take reasoning low
    else:
        # Metadata driven: gemini-3.6-flash has mandatory reasoning (default medium eats the
        # whole max_tokens -> finish_reason=length), gemini-3.1-flash-lite can turn it off.
        reasoning_cfg = _openrouter_reasoning_config(model_name)
    reasoning_active = bool(reasoning_cfg) and str(reasoning_cfg.get('effort', '')).lower() != 'none'
    base_out = int(est_tokens * 1.6)
    if reasoning_active:
        base_out += 2048
    max_out = max(1024, min(_or_max_tokens_cap, base_out))
    payload = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": json.dumps(json_input, ensure_ascii=False)},
        ],
        "max_tokens": max_out,
        "response_format": {"type": "json_object"},
    }
    provider = _openrouter_provider_for(model_name)
    routing = {"allow_fallbacks": False, "data_collection": "deny", "require_parameters": True}
    if provider:
        routing["only"] = [provider]
    payload["provider"] = routing
    payload["usage"] = {"include": True}
    if reasoning_cfg:
        payload['reasoning'] = reasoning_cfg
    if not model_l.startswith('anthropic/claude') and _openrouter_supports_param(model_name, 'temperature'):
        payload['temperature'] = max(0.0, min(2.0, temperature if temperature is not None else 0.2))

    headers = {
        'Authorization': f'Bearer {api_key}',
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'User-Agent': 'SubStudio/1.0',
        'X-Title': 'SubStudio',
        'HTTP-Referer': 'https://kodi.tv',
    }

    _log_debug(f"OpenRouter API call: model={model_name}, key=...{api_key[-4:]}, "
               f"{len(texts_dict)} texts, max_tokens={max_out}, reasoning={payload.get('reasoning')}, "
               f"provider={provider or 'auto'}, language={target_lang}, timeout={timeout}s")

    result_container = {'response': None, 'error': None, 'code': 0, 'retry_after': 0.0, 'reason': ''}

    def _do_request():
        try:
            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            req = urllib.request.Request(OPENROUTER_URL, data=body, headers=headers, method='POST')
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                result_container['response'] = resp.read().decode('utf-8')
        except urllib.error.HTTPError as e:
            result_container['code'] = e.code
            try:
                ra = e.headers.get('Retry-After') if getattr(e, 'headers', None) else None
                result_container['retry_after'] = float(ra) if ra else 0.0
            except Exception:
                result_container['retry_after'] = 0.0
            try:
                body_text = e.read().decode('utf-8', errors='replace')
                result_container['error'] = body_text[:500]
                try:
                    eb = json.loads(body_text)
                    eo = eb.get('error') if isinstance(eb, dict) else None
                    meta = eo.get('metadata') if isinstance(eo, dict) else None
                    if isinstance(meta, dict) and meta.get('reason'):
                        result_container['reason'] = str(meta.get('reason'))
                except Exception:
                    pass
            except Exception:
                result_container['error'] = str(e)
        except Exception as e:
            result_container['error'] = f"{type(e).__name__}: {e}"

    req_thread = threading.Thread(target=_do_request, daemon=True)
    req_thread.start()
    while req_thread.is_alive():
        req_thread.join(timeout=1.0)
        if not _player_has_media():
            return None, -1

    global _last_retry_after, _last_or_error_reason, _or_inflight_count
    _last_retry_after = 0.0
    _last_or_error_reason = ''
    if result_container['code'] > 0:
        _last_or_error_reason = result_container.get('reason') or ''
        _last_or_error_body = result_container.get('error') or ''
        if result_container['code'] == 429 and result_container['retry_after']:
            _last_retry_after = result_container['retry_after']
        _log_error(f"HTTP Error {result_container['code']} from OpenRouter API: {result_container['error']}")
        return None, result_container['code']
    if not result_container['response']:
        if result_container['error']:
            _log_error(f"OpenRouter connection/timeout error: {result_container['error']}")
        else:
            _log_error("OpenRouter timeout expired or response was completely empty.")
        return None, 0

    try:
        res_data = json.loads(result_container['response'])
    except Exception:
        return None, 0

    if isinstance(res_data, dict) and res_data.get('error'):
        err = res_data['error']
        code = err.get('code', 0) if isinstance(err, dict) else 0
        try:
            code = int(code)
        except Exception:
            code = 0
        try:
            meta = err.get('metadata') if isinstance(err, dict) else None
            if isinstance(meta, dict) and meta.get('reason'):
                _last_or_error_reason = str(meta.get('reason'))
        except Exception:
            pass
        _last_or_error_body = str(err)[:500]
        _log_error(f"OpenRouter API error: {str(err)[:300]}")
        return None, code or 0

    finish_reason = None
    usage = {}
    try:
        choice = res_data['choices'][0]
        finish_reason = choice.get('finish_reason')
        usage = res_data.get('usage') or {}
        message = choice.get('message') or {}
        content = message.get('content')
        if isinstance(content, list):
            content = ''.join(str(part.get('text', '')) for part in content if isinstance(part, dict))
    except Exception:
        return None, 0
    if finish_reason == 'length':
        c = content or ''
        reasoning_text = message.get('reasoning') if isinstance(message, dict) else None
        comp_tokens = usage.get('completion_tokens') if isinstance(usage, dict) else None
        r_tokens = None
        if isinstance(usage, dict) and isinstance(usage.get('completion_tokens_details'), dict):
            r_tokens = usage['completion_tokens_details'].get('reasoning_tokens')
        _log_warn(f"OpenRouter response TRUNCATED (finish_reason=length, max_tokens={max_out}, "
                  f"completion_tokens={comp_tokens}, reasoning_tokens={r_tokens}, content_len={len(c)}, "
                  f"reasoning_len={len(reasoning_text or '')}, model={model_name}, reasoning_cfg={payload.get('reasoning')})")
        _log_warn(f"OpenRouter truncated content: head={c[:300]!r} tail={c[-200:]!r}")
        if reasoning_text:
            _log_warn(f"OpenRouter reasoning head: {str(reasoning_text)[:200]!r}")
        if 'reasoning' not in payload and reasoning_override is None:
            _log_warn(f"OpenRouter: retrying once with reasoning=minimal for {model_name}")
            return translate_openrouter(texts_dict, target_lang, api_key, model_name, timeout=timeout,
                                        thinking_level=thinking_level, temperature=temperature,
                                        reasoning_override={'effort': 'minimal'})
        return None, "TRUNCATED"
    if not content:
        _log_warn(f"OpenRouter returned empty content (finish_reason={finish_reason}, model={model_name}, usage={usage})")
        return None, 0

    parsed_json = _extract_json_payload(content)
    result = _translation_dict_from_json(parsed_json) if parsed_json is not None else None
    if not result:
        _log_error(f"OpenRouter JSON Parse Error or empty translation (finish_reason={finish_reason}, usage={usage}). "
                   f"head={content[:160]!r} tail={content[-100:]!r}")
        return None, 0
    _log_debug(f"OpenRouter usage: {usage} finish_reason={finish_reason}")
    _or_inflight_count = 0
    return result, 0


def translate_openai_direct(texts_dict, target_lang, api_key, model_name=None, timeout=API_TIMEOUT, temperature=0.2):
    """OpenAI direct (ChatGPT), like Nuvio: chat/completions, json_object, reasoning_effort low for gpt-6."""
    global _last_or_error_body, _last_retry_after
    _last_or_error_body = ''
    _last_retry_after = 0.0
    model = model_name or OPENAI_DEFAULT_MODEL
    prompt = _build_prompt(target_lang, len(texts_dict), json_object=True)
    json_input = [{"index": str(k), "text": v} for k, v in texts_dict.items()]
    short = str(model or '').lower().split('/')[-1]
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": json.dumps(json_input, ensure_ascii=False)},
        ],
        "response_format": {"type": "json_object"},
    }
    reasoning = short.startswith(('gpt-5', 'gpt-6', 'gpt-oss')) or bool(re.match(r'^o\d', short))
    if reasoning:
        payload["reasoning_effort"] = "low"
    else:
        payload["temperature"] = max(0.0, min(2.0, temperature if temperature is not None else 0.2))
    headers = {
        'Authorization': f'Bearer {api_key}',
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'User-Agent': 'SubStudio/1.0',
    }
    _log_debug(f"OpenAI API call: model={model}, key=...{api_key[-4:]}, "
               f"{len(texts_dict)} texts, language={target_lang}, timeout={timeout}s")

    result_container = {'response': None, 'error': None, 'code': 0, 'retry_after': 0.0}

    def _do_request():
        try:
            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            req = urllib.request.Request(OPENAI_URL, data=body, headers=headers, method='POST')
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                result_container['response'] = resp.read().decode('utf-8')
        except urllib.error.HTTPError as e:
            result_container['code'] = e.code
            try:
                ra = e.headers.get('Retry-After') if getattr(e, 'headers', None) else None
                result_container['retry_after'] = float(ra) if ra else 0.0
            except Exception:
                result_container['retry_after'] = 0.0
            try:
                result_container['error'] = e.read().decode('utf-8', errors='replace')[:500]
            except Exception:
                result_container['error'] = str(e)
        except Exception as e:
            result_container['error'] = f"{type(e).__name__}: {e}"

    req_thread = threading.Thread(target=_do_request, daemon=True)
    req_thread.start()
    while req_thread.is_alive():
        req_thread.join(timeout=1.0)
        if not _player_has_media():
            return None, -1

    if result_container['code'] > 0:
        _last_or_error_body = result_container['error'] or ''
        if result_container['code'] == 429 and result_container['retry_after']:
            _last_retry_after = result_container['retry_after']
        _log_error(f"HTTP Error {result_container['code']} from OpenAI API: {result_container['error']}")
        return None, result_container['code']
    if not result_container['response']:
        if result_container['error']:
            _log_error(f"OpenAI connection/timeout error: {result_container['error']}")
        else:
            _log_error("OpenAI timeout expired or response was completely empty.")
        return None, 0

    try:
        res_data = json.loads(result_container['response'])
    except Exception:
        return None, 0
    if isinstance(res_data, dict) and res_data.get('error'):
        err = res_data['error']
        code = 0
        try:
            code = int(err.get('code', 0)) if isinstance(err, dict) else 0
        except Exception:
            code = 0
        _last_or_error_body = str(err)[:500]
        _log_error(f"OpenAI API error: {str(err)[:300]}")
        return None, code

    finish_reason = None
    usage = {}
    try:
        choice = res_data['choices'][0]
        finish_reason = choice.get('finish_reason')
        usage = res_data.get('usage') or {}
        message = choice.get('message') or {}
        content = message.get('content')
        if isinstance(content, list):
            content = ''.join(str(part.get('text', '')) for part in content if isinstance(part, dict))
    except Exception:
        return None, 0
    if finish_reason == 'length':
        c = content or ''
        _log_warn(f"OpenAI response TRUNCATED (finish_reason=length, model={model}, usage={usage}) "
                  f"content_len={len(c)} head={c[:200]!r} tail={c[-150:]!r}")
        return None, "TRUNCATED"
    if finish_reason == 'content_filter':
        _log_warn(f"OpenAI content_filter on {model}")
        return None, "BAD_ANSWER"
    try:
        if isinstance(message, dict) and message.get('refusal') is not None:
            _log_warn(f"OpenAI refusal on {model}: {str(message.get('refusal'))[:200]}")
            return None, "BAD_ANSWER"
    except Exception:
        pass
    if not content:
        _log_warn(f"OpenAI returned empty content (finish_reason={finish_reason}, model={model}, usage={usage})")
        return None, 0

    parsed_json = _extract_json_payload(content)
    result = _translation_dict_from_json(parsed_json) if parsed_json is not None else None
    if not result:
        _log_error(f"OpenAI JSON Parse Error or empty translation (finish_reason={finish_reason}, usage={usage}). "
                   f"head={content[:160]!r} tail={content[-100:]!r}")
        return None, 0
    _log_debug(f"OpenAI usage: {usage} finish_reason={finish_reason}")
    return result, 0


def translate_claude_direct(texts_dict, target_lang, api_key, model_name=None, timeout=API_TIMEOUT):
    """Claude direct (Anthropic Messages API), like Nuvio: max_tokens 16000, system prompt, JSON text reply."""
    global _last_or_error_body, _last_retry_after
    _last_or_error_body = ''
    _last_retry_after = 0.0
    model = model_name or CLAUDE_DEFAULT_MODEL
    prompt = _build_prompt(target_lang, len(texts_dict), json_object=True)
    json_input = [{"index": str(k), "text": v} for k, v in texts_dict.items()]
    payload = {
        "model": model,
        "max_tokens": 16000,
        "system": prompt,
        "messages": [{"role": "user", "content": json.dumps(json_input, ensure_ascii=False)}],
    }
    headers = {
        'x-api-key': api_key,
        'anthropic-version': CLAUDE_API_VERSION,
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'User-Agent': 'SubStudio/1.0',
    }
    _log_debug(f"Claude API call: model={model}, key=...{api_key[-4:]}, "
               f"{len(texts_dict)} texts, language={target_lang}, timeout={timeout}s")

    result_container = {'response': None, 'error': None, 'code': 0, 'retry_after': 0.0}

    def _do_request():
        try:
            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            req = urllib.request.Request(CLAUDE_URL, data=body, headers=headers, method='POST')
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                result_container['response'] = resp.read().decode('utf-8')
        except urllib.error.HTTPError as e:
            result_container['code'] = e.code
            try:
                ra = e.headers.get('Retry-After') if getattr(e, 'headers', None) else None
                result_container['retry_after'] = float(ra) if ra else 0.0
            except Exception:
                result_container['retry_after'] = 0.0
            try:
                result_container['error'] = e.read().decode('utf-8', errors='replace')[:500]
            except Exception:
                result_container['error'] = str(e)
        except Exception as e:
            result_container['error'] = f"{type(e).__name__}: {e}"

    req_thread = threading.Thread(target=_do_request, daemon=True)
    req_thread.start()
    while req_thread.is_alive():
        req_thread.join(timeout=1.0)
        if not _player_has_media():
            return None, -1

    if result_container['code'] > 0:
        _last_or_error_body = result_container['error'] or ''
        if result_container['code'] == 429 and result_container['retry_after']:
            _last_retry_after = result_container['retry_after']
        _log_error(f"HTTP Error {result_container['code']} from Claude API: {result_container['error']}")
        return None, result_container['code']
    if not result_container['response']:
        if result_container['error']:
            _log_error(f"Claude connection/timeout error: {result_container['error']}")
        else:
            _log_error("Claude timeout expired or response was completely empty.")
        return None, 0

    try:
        res_data = json.loads(result_container['response'])
    except Exception:
        return None, 0
    if isinstance(res_data, dict) and res_data.get('error'):
        err = res_data['error']
        _last_or_error_body = str(err)[:500]
        _log_error(f"Claude API error: {str(err)[:300]}")
        return None, 0

    stop_reason = res_data.get('stop_reason') if isinstance(res_data, dict) else None
    usage = res_data.get('usage') or {}
    content_blocks = res_data.get('content') or []
    text = ''
    try:
        for block in content_blocks:
            if isinstance(block, dict) and block.get('type') == 'text':
                text += str(block.get('text', ''))
    except Exception:
        text = ''
    if stop_reason == 'refusal':
        _log_warn(f"Claude refusal (model={model}, usage={usage})")
        return None, "BAD_ANSWER"
    if stop_reason == 'max_tokens':
        _log_warn(f"Claude response TRUNCATED (stop_reason=max_tokens, model={model}, usage={usage}) "
                  f"content_len={len(text)} head={text[:200]!r} tail={text[-150:]!r}")
        return None, "TRUNCATED"
    if not text:
        _log_warn(f"Claude returned empty content (stop_reason={stop_reason}, model={model}, usage={usage})")
        return None, 0

    parsed_json = _extract_json_payload(text)
    result = _translation_dict_from_json(parsed_json) if parsed_json is not None else None
    if not result:
        _log_error(f"Claude JSON Parse Error or empty translation (stop_reason={stop_reason}, usage={usage}). "
                   f"head={text[:160]!r} tail={text[-100:]!r}")
        return None, 0
    _log_debug(f"Claude usage: {usage} stop_reason={stop_reason}")
    return result, 0


# ═══════════════════════════════════════════════════════════════════
#  SUBMAKER API CALL (ElfHosted public instance, user's session token)
# ═══════════════════════════════════════════════════════════════════
def _submaker_ts(seconds):
    seconds = max(0, int(seconds))
    return f"{seconds // 3600:02d}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d},000"


def _build_submaker_srt(texts_dict):
    items = list(texts_dict.items())
    blocks = []
    for pos, (bid, text) in enumerate(items):
        blocks.append(
            f"{pos + 1}\n{_submaker_ts(pos)} --> {_submaker_ts(pos + 1)}\n{text}\n"
        )
    return "\n".join(blocks), items


def translate_submaker(texts_dict, target_lang, token, model_name=None, timeout=SUBMAKER_TIMEOUT):
    srt_text, items = _build_submaker_srt(texts_dict)
    payload = {
        "content": srt_text,
        "targetLanguage": target_lang,
        "configStr": token,
    }
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "text/plain",
        "X-Title": "SubStudio",
    }
    _log_debug(f"SubMaker API call: token=...{token[-4:]}, {len(texts_dict)} texts, language={target_lang}, timeout={timeout}s")

    result_container = {'response': None, 'error': None, 'code': 0}

    def _do_request():
        try:
            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            req = urllib.request.Request(SUBMAKER_URL, data=body, headers=headers, method='POST')
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                result_container['response'] = resp.read().decode('utf-8', errors='replace')
        except urllib.error.HTTPError as e:
            result_container['code'] = e.code
            try:
                result_container['error'] = e.read().decode('utf-8', errors='replace')[:300]
            except Exception:
                result_container['error'] = str(e)
        except Exception as e:
            result_container['error'] = f"{type(e).__name__}: {e}"

    req_thread = threading.Thread(target=_do_request, daemon=True)
    req_thread.start()
    while req_thread.is_alive():
        req_thread.join(timeout=1.0)
        if not _player_has_media():
            return None, -1

    if result_container['code'] > 0:
        _log_error(f"HTTP Error {result_container['code']} from SubMaker API: {result_container['error']}")
        return None, result_container['code']
    if not result_container['response']:
        if result_container['error']:
            _log_error(f"SubMaker connection/timeout error: {result_container['error']}")
        else:
            _log_error("SubMaker timeout expired or response was completely empty.")
        return None, 0

    raw_text = result_container['response'].lstrip('\ufeff\r\n')
    error_pos = raw_text.find('[TRANSLATION_ERROR]')
    if error_pos != -1:
        message = raw_text[error_pos + len('[TRANSLATION_ERROR]'):].strip().replace('\n', ' ')[:240]
        _log_error(f"SubMaker translation error: {message}")
        return None, 0

    parsed_blocks = parse_srt(raw_text)
    if not parsed_blocks:
        _log_error("SubMaker returned no subtitle blocks.")
        return None, 0
    if len(parsed_blocks) != len(items):
        _log_warn(f"SubMaker block count mismatch: sent {len(items)}, got {len(parsed_blocks)}")
        return None, 0

    result = {}
    for (orig_bid, _orig_text), (_p_bid, _p_timing, translated) in zip(items, parsed_blocks):
        result[str(orig_bid)] = translated
    return result, 0


# ═══════════════════════════════════════════════════════════════════
#  INTERJECTION CLEANUP FROM SOURCE AND TRANSLATED TEXT
# ═══════════════════════════════════════════════════════════════════
# 1. Interjections for SOURCE text (English)
_INTERJECTIONS_SRC = {
    'aa','aaaa','aaa','aaaaah','aaaah','aaah','aah','aargh','agh',
    'ah','a-ha','aha','ahem','ahh','ahhh','ahhhh','argh','aw','aww',
    'awww','bleah','eh','ehh','ehhh','ehm','er','erm','err','errr',
    'gah','ha','hahaha','heh','hm','hmm','hmmm','hmph','hoho',
    'hoo','huh','mh','mhm','mm','mmhmm','mm-hmm','mmm','mmmm','mmm-hmm',
    'mwah','oh','ohh','ohhh','oo','ooh','ooh-la-la','oooh',
    'oops','ops','ouch','ow','oww','owww','pf','pff','pfff','pffft',
    'pfft','phew','pssh','psst','sh','shh','shhh','ssh','ssshh','sst',
    'uf','uff','ugh','ughh','uh','uh-oh','uh-huh','uhh','uhhh','uhm','uhmm',
    'uhu','uhuu','um','umm','uu','whew','whoa','whoo','whoo-hoo','woo-hoo',
    'whooo','whoooo','whoooooo','whoop','whoops','whup','wooh','woo-hoo-hoo',
    'wow','yikes','yoo','yoo-hoo','haha','hehe',
}

# 2. Interjections for TRANSLATED text (Romanian + English)
_INTERJECTIONS_DST = _INTERJECTIONS_SRC.union({
    'ăă','ăăă','ăăăă','ăăăăă','îhî', 'ptiu','brr'
})


def _is_only_interjections(text, is_translated=False):
    words = re.split(r'[,;.!?\s…]+', text)
    words = [w.strip() for w in words if w.strip()]
    if not words:
        return True
    
    current_dict = _INTERJECTIONS_DST if is_translated else _INTERJECTIONS_SRC
    return all(w.lower() in current_dict for w in words)


def _clean_interjections(text, is_translated=False):
    """Removes interjections. Uses the correct dictionary based on the stage."""
    if not text or not text.strip():
        return text

    current_dict = _INTERJECTIONS_DST if is_translated else _INTERJECTIONS_SRC
    _WORD_PAT = r'[A-Za-zăâîșțĂÂÎȘȚÀ-žА-я\-]+'

    lines = text.split('\n')
    cleaned_lines = []

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue

        is_dialogue = False
        dialogue_text = stripped

        if re.match(r'^-\s*', stripped):
            is_dialogue = True
            dialogue_text = re.sub(r'^-\s*', '', stripped).strip()
        elif stripped in ('-', '-.', '-!', '-?'):
            continue

        if not dialogue_text:
            continue

        word_check = dialogue_text.rstrip('.!?,;:… ').strip()
        if not word_check or _is_only_interjections(word_check, is_translated):
            continue

        cleaned = dialogue_text
        
        # ── BEGINNING ──
        for _ in range(5):
            match = re.match(r'^(' + _WORD_PAT + r')\s*[,!.;:\s]+\s*(.+)$', cleaned, re.IGNORECASE | re.UNICODE)
            if match:
                word = match.group(1).strip()
                rest = match.group(2).strip()
                if word.lower() in current_dict and rest:
                    if word[0].isupper():
                        cleaned = (rest[0].upper() + rest[1:] if len(rest) > 1 else rest.upper())
                    else:
                        cleaned = rest
                else:
                    break
            else:
                break

        # ── END ──
        for _ in range(3):
            match = re.search(r'^(.+?)\s*[,;:\s]+\s*(' + _WORD_PAT + r')\s*([,;:.!?…]*)\s*$', cleaned, re.IGNORECASE | re.UNICODE)
            if match:
                main  = match.group(1).strip()
                word  = match.group(2).strip()
                trail = match.group(3).strip()
                if word.lower() in current_dict and main:
                    # FIX: Preserve EXACT original punctuation (?, !, ending comma, or ellipses).
                    # We no longer force adding a period.
                    cleaned = main + trail
                else:
                    break
            else:
                break

        # ── MIDDLE ──
        _inj_alt = '|'.join(re.escape(i) for i in sorted(current_dict, key=len, reverse=True))
        
        # NEW: Interjection followed by ellipses ("E, ăă..." -> "E...")
        cleaned = re.sub(
            r',\s*(?:' + _inj_alt + r')\s*([.!?…]+)',
            r'\1',
            cleaned, flags=re.IGNORECASE | re.UNICODE
        )
        
        cleaned = re.sub(r',\s*(?:' + _inj_alt + r')\s*,', ', ', cleaned, flags=re.IGNORECASE | re.UNICODE)
        
        if is_translated:
            # Remove the filler "gen" (translation of "like")
            cleaned = re.sub(r',\s*gen\s*,', ', ', cleaned, flags=re.IGNORECASE | re.UNICODE)
            cleaned = re.sub(r',\s*gen\s*([.!?…]+)$', r'\1', cleaned, flags=re.IGNORECASE | re.UNICODE)

        # Clean any remaining double spaces or commas
        cleaned = re.sub(r'\s{2,}', ' ', cleaned).strip()
        cleaned = re.sub(r',\s*,', ',', cleaned).strip()

        # ── AFTER PERIOD IN THE MIDDLE (e.g. "Thanks. Uh, I really don't" -> "Thanks. I really don't") ──
        # Remove the interjection if it's after . ! ?
        cleaned = re.sub(
            r'([.!?])\s+(?:' + _inj_alt + r')\s*[,\s]+\s*(.)',
            lambda m: m.group(1) + ' ' + m.group(2).upper(),
            cleaned, flags=re.IGNORECASE | re.UNICODE
        )
        
        # NEW: Remove the interjection if it's trapped EXACTLY BETWEEN PERIODS ("Yes. Mm-hmm. Thanks.")
        # Turns ". Mm-hmm." into a simple period "."
        cleaned = re.sub(
            r'([.!?])\s*(?:' + _inj_alt + r')\s*([.!?])',
            r'\1',
            cleaned, flags=re.IGNORECASE | re.UNICODE
        )

        cleaned = cleaned.strip()

        final_check = cleaned.rstrip('.!?,;:… ').strip()
        if not final_check or _is_only_interjections(final_check, is_translated):
            continue

        if is_dialogue:
            cleaned_lines.append(f"- {cleaned}")
        else:
            cleaned_lines.append(cleaned)

    if len(cleaned_lines) == 1 and cleaned_lines[0].startswith('- '):
        cleaned_lines[0] = cleaned_lines[0][2:].strip()

    result = '\n'.join(cleaned_lines)
    # FIX: We allow the script to return an EMPTY STRING (meaning it completely deletes the line)
    # if the line was just an interjection, instead of returning the original text.
    return result.strip()


# ═══════════════════════════════════════════════════════════════════
#  HEARING IMPAIRED (HI) CLEANUP
# ═══════════════════════════════════════════════════════════════════
def _clean_hi_text(text):
    """
    Removes hearing impaired content from the SRT text:
    - Text in square brackets (even multi-line): [DOOR SLAMS] → removed
    - UPPERCASE speaker prefix: MARIA: text → text
    """
    if not text or not text.strip():
        return text

    # FIX: Delete brackets even if the text is split across 2 lines (using re.DOTALL)
    text = re.sub(r'\[.*?\]', '', text, flags=re.DOTALL)

    lines = text.split('\n')
    cleaned = []
    for line in lines:
        s = line.strip()
        if not s:
            continue

        # Remove UPPERCASE_SPEAKER prefix:
        s = re.sub(
            r'^(-\s*)?([A-ZÀ-Ü][A-ZÀ-Ü0-9\.\s]{1,28}):\s*',
            lambda m: (m.group(1) or ''),
            s
        )
        s = s.strip()
        if s:
            cleaned.append(s)

    return '\n'.join(cleaned)


# ═══════════════════════════════════════════════════════════════════
#  FIX DOUBLE-DASH → ELLIPSIS
# ═══════════════════════════════════════════════════════════════════
def _fix_double_dash(text):
    """Converts -- into ... or removes it at the start of a line."""
    if not text: return text
    # Remove double-dash from the beginning of the line (Ex: '--She thought' -> 'She thought')
    text = re.sub(r'^--+\s*', '', text, flags=re.MULTILINE)
    # Turn the remaining -- into ...
    text = re.sub(r'--+', '...', text)
    return text


# ═══════════════════════════════════════════════════════════════════
#  REBALANCING / SPLITTING SUBTITLE LINES
# ═══════════════════════════════════════════════════════════════════
SINGLE_LINE_MAX     = 42
REBALANCE_THRESHOLD = 18

def _rebalance_lines(text):
    """
    Translated text post-processing:
    1) If it has 3 or more lines → force merge to max 2.
    2) Single line > 43 visible chars → split into two balanced lines.
    3) Two unbalanced lines or one line > 43 chars → rebalance.
    Skips dialogue blocks (with '-').
    Keeps tags (<i>, </i>, ♪) intact.
    """
    if not text or not text.strip():
        return text

    # Clean empty lines and form a clear list
    lines = [l.strip() for l in text.split('\n') if l.strip()]

    # --- 3 LINES BUG FIX ---
    if len(lines) > 2:
        new_lines = []
        for line in lines:
            if line.startswith('-') or not new_lines:
                new_lines.append(line)
            else:
                new_lines[-1] = new_lines[-1] + " " + line
        
        while len(new_lines) > 2:
            next_line = new_lines.pop(1)
            if next_line.startswith('-'):
                next_line = next_line[1:].strip()
            new_lines[0] = new_lines[0] + " " + next_line

        text = '\n'.join(new_lines)
        lines = new_lines
    # -------------------------

    # Extract HTML just to correctly read the dash and see if there are 2 different speakers
    c1_clean = re.sub(r'<[^>]+>', '', lines[0] if len(lines) > 0 else '').strip()
    c2_clean = re.sub(r'<[^>]+>', '', lines[1] if len(lines) > 1 else '').strip()

    is_two_speakers = len(lines) == 2 and c2_clean.startswith('-')

    def visible(t):
        """Visible length, just without HTML tags. The ♪ symbol remains for true width calculation."""
        return re.sub(r'</?[a-zA-Z]+>', '', t).strip()

    def _find_smart_split(full_text, full_clean):
        ideal = len(full_clean) // 2
        space_indices = [m.start() for m in re.finditer(r'\s', full_clean)]
        
        if not space_indices:
            return None
            
        best_idx = -1
        best_score = 99999
        
        for idx in space_indices:
            l1_len = idx
            l2_len = len(full_clean) - idx - 1
            
            penalty = 1000 if (l1_len > SINGLE_LINE_MAX or l2_len > SINGLE_LINE_MAX) else 0
                
            bonus = 0
            if idx > 0:
                prev_char = full_clean[idx-1]
                if prev_char in '.?!':
                    bonus = -12
                elif prev_char == ',':
                    bonus = -6
                    
            distance = abs(idx - ideal)
            score = distance + penalty + bonus
            
            if score < best_score:
                best_score = score
                best_idx = idx
                
        if best_idx == -1:
            return None
            
        if best_score >= 1000:
            best_idx = min(space_indices, key=lambda i: abs(i - ideal))
            
        n_words = len(full_clean[:best_idx].strip().split())
        
        parts = re.split(r'(\s+)', full_text)
        word_count = 0
        split_idx = -1
        
        for i, part in enumerate(parts):
            if part.strip():
                clean_part = re.sub(r'</?[a-zA-Z]+>|♪', '', part).strip()
                if clean_part:
                    word_count += 1
            if word_count == n_words:
                split_idx = i
                break
                
        if split_idx == -1:
            return None
            
        l1 = "".join(parts[:split_idx + 1]).strip()
        l2 = "".join(parts[split_idx + 1:]).strip()
        return l1, l2

    #  Path 1: SINGLE LINE TOO LONG
    if len(lines) == 1 and not is_two_speakers:
        vis = visible(text)
        if len(vis) > SINGLE_LINE_MAX:
            result = _find_smart_split(text, vis)
            if result:
                return f"{result[0]}\n{result[1]}"

    #  Path 2: TWO LINES
    elif len(lines) == 2 and not is_two_speakers:
        c1 = visible(lines[0])
        c2 = visible(lines[1])

        # Short lines merge (Single sentence merge)
        if len(c1) + 1 + len(c2) <= SINGLE_LINE_MAX:
            merged = f"{lines[0].strip()} {lines[1].strip()}"
            merged = re.sub(r'</i>\s*<i>', ' ', merged)
            return merged

        # Rebalancing
        if abs(len(c1) - len(c2)) > REBALANCE_THRESHOLD or len(c1) > SINGLE_LINE_MAX or len(c2) > SINGLE_LINE_MAX:
            if len(c1) <= SINGLE_LINE_MAX and len(c2) <= SINGLE_LINE_MAX and c1 and c1[-1] in '.?!':
                return text

            has_internal_italic = (
                ('</i>' in lines[0] and not lines[0].strip().endswith('</i>')) or
                ('</i>' in lines[1] and not lines[1].strip().endswith('</i>'))
            )
            if has_internal_italic:
                return text

            full_orig = f"{lines[0].strip()} {lines[1].strip()}"
            full_clean = f"{c1} {c2}"
            result = _find_smart_split(full_orig, full_clean)
            if result:
                return f"{result[0]}\n{result[1]}"

    return text


def _fix_dialog_format(text):
    """Fixes dialog line formatting and removes orphan dashes."""
    if not text: return text
    lines = text.split('\n')
    
    for i in range(len(lines)):
        m_html = re.match(r'^(<[^>]+>)*', lines[i])
        html_prefix = m_html.group(0) if m_html else ''
        content = lines[i][len(html_prefix):].lstrip()
        
        m_dash = re.match(r'^-\s*', content)
        dash_prefix = '- ' if m_dash else ''
        content = content[len(m_dash.group(0)):] if m_dash else content
        
        content = re.sub(r'^\.\.\.+\s*', '', content)
        content = re.sub(r'^…+\s*', '', content)
        
        lines[i] = html_prefix + dash_prefix + content

    if len(lines) == 2:
        l1_clean = re.sub(r'<[^>]+>', '', lines[0]).strip()
        l2_clean = re.sub(r'<[^>]+>', '', lines[1]).strip()
        
        # Valid dialog: Line 2 has a dash, force dash on Line 1 too
        if l2_clean.startswith('-') and l1_clean and not l1_clean.startswith('-'):
            m_html = re.match(r'^(<[^>]+>)*', lines[0])
            idx = len(m_html.group(0)) if m_html else 0
            lines[0] = lines[0][:idx] + '- ' + lines[0][idx:]
            
        # FALSE DIALOG: Line 1 has a dash, but Line 2 does NOT!
        # Completely remove the orphan dash from the first line.
        elif l1_clean.startswith('-') and not l2_clean.startswith('-'):
            lines[0] = re.sub(r'^(<[^>]+>)*-\s*', r'\1', lines[0])

    # FALSE DIALOG: Only one line left in the block, but it has a dash. We remove it.
    if len(lines) == 1:
        lines[0] = re.sub(r'^(<[^>]+>)*-\s*', r'\1', lines[0])

    return '\n'.join(lines)


def _split_inline_dialogue(text):
    """
    Forces split onto 2 lines if 2 speakers are on the same line.
    Ex: '...fruits? -Cheese.' -> '...fruits?\n-Cheese.'
    """
    if not text: return text
    # Look for punctuation (. ! ? ") followed by a space (optional) and a dialog dash
    text = re.sub(r'([.!?"])\s*(-\s*\S)', r'\1\n\2', text)
    return text

def _restore_formatting(original, translated):
    """Restores and balances forgotten or unbalanced <i> and ♪ tags."""
    if not translated: return translated
    orig_clean = original.strip()
    tr_clean = translated.strip()

    # 1. Recover musical notes COMPLETELY forgotten by Gemini
    if '♪' in orig_clean and '♪' not in tr_clean:
        if orig_clean.startswith('♪') and orig_clean.endswith('♪'):
            tr_clean = f"♪ {tr_clean} ♪"
        elif orig_clean.startswith('♪'):
            tr_clean = f"♪ {tr_clean}"
        elif orig_clean.endswith('♪'):
            tr_clean = f"{tr_clean} ♪"

    # 2. Recover COMPLETELY forgotten italic
    if orig_clean.startswith('<i>') and orig_clean.endswith('</i>') and not (tr_clean.startswith('<i>') and tr_clean.endswith('</i>')):
        # Remove any stray italic fragments inside and wrap everything
        tr_clean = re.sub(r'</?i>', '', tr_clean)
        tr_clean = f"<i>{tr_clean}</i>"

    # 3. Balance orphan quotes
    if tr_clean.count('"') % 2 != 0:
        if tr_clean.lstrip('<i>- ♪').startswith('"'):
            if tr_clean.endswith('</i>'):
                tr_clean = tr_clean[:-4] + '"</i>'
            elif tr_clean.endswith('♪'):
                tr_clean = tr_clean[:-1].strip() + '" ♪'
            else:
                tr_clean += '"'
        elif tr_clean.rstrip('</i>♪ ').endswith('"'):
            if tr_clean.startswith('<i>'):
                tr_clean = '<i>"' + tr_clean[3:]
            elif tr_clean.startswith('♪ '):
                tr_clean = '♪ "' + tr_clean[2:]
            elif tr_clean.startswith('- '):
                tr_clean = '- "' + tr_clean[2:]
            else:
                tr_clean = '"' + tr_clean

    # 4. SMART LINE BALANCING (Musical Notes and Italics)
    lines = tr_clean.split('\n')
    
    # Check if the block is a dialog (2 lines, both with a dash at the start, excluding tags)
    def is_dialog_line(l):
        return l.lstrip('<i>♪ ').startswith('-')
        
    is_dialogue = len(lines) == 2 and is_dialog_line(lines[0]) and is_dialog_line(lines[1])
    
    if is_dialogue:
        # Balance each speaker independently
        new_lines = []
        for line in lines:
            prefix = ""
            content = line.strip()
            
            # Extract prefixes so we don't mess up dashes
            m = re.match(r'^(?:<i>|♪|\s)*-\s*', content)
            if m:
                prefix_raw = m.group(0)
                content = content[len(prefix_raw):].strip()
                prefix = "- "
            elif content.startswith('-'):
                prefix = "- "
                content = content[1:].strip()
            
            # Balance ♪
            if content.startswith('♪') and not content.endswith('♪'): content += " ♪"
            elif content.endswith('♪') and not content.startswith('♪'): content = "♪ " + content
            
            # Balance <i>
            if content.startswith('<i>') and not content.endswith('</i>'): content += "</i>"
            elif content.endswith('</i>') and not content.startswith('<i>'): content = "<i>" + content
            
            # Put the dash prefix back inside the tags for aesthetics
            if prefix:
                if content.startswith('♪') or content.startswith('<i>'):
                    content = re.sub(r'^(♪\s*|<i>\s*)+', r'\g<0>- ', content)
                else:
                    content = "- " + content
                    
            new_lines.append(content)
        tr_clean = '\n'.join(new_lines)
        
    else:
        # Normal block (a single sentence spread over 1 or 2 lines)
        content = tr_clean.strip()
        
        # Identify if it has a dash at the start
        has_dash = False
        if content.lstrip('<i>♪ ').startswith('-'):
            has_dash = True
            content = content.replace('- ', '', 1).strip()
            
        # Balance ♪ at the BLOCK level
        if content.startswith('♪') and not content.endswith('♪'): content += " ♪"
        elif content.endswith('♪') and not content.startswith('♪'): content = "♪ " + content
        
        # Balance <i> at the BLOCK level
        if content.startswith('<i>') and not content.endswith('</i>'): content += "</i>"
        elif content.endswith('</i>') and not content.startswith('<i>'): content = "<i>" + content
        
        # Restore the dash (if it was just one speaker with a sentence on 2 lines)
        if has_dash:
            if content.startswith('♪') or content.startswith('<i>'):
                content = re.sub(r'^(♪\s*|<i>\s*)+', r'\g<0>- ', content)
            else:
                content = "- " + content
                
        tr_clean = content

    # Final cleanups (correct tag arrangement: always ♪ in front of <i>)
    tr_clean = tr_clean.replace('<i>♪', '♪ <i>').replace('♪</i>', '</i> ♪')
    tr_clean = re.sub(r'\s+♪$', ' ♪', tr_clean)
    tr_clean = re.sub(r'^♪\s+', '♪ ', tr_clean)
    tr_clean = re.sub(r'♪\s+♪', '♪', tr_clean) # Remove duplicates
    
    return tr_clean


# ═══════════════════════════════════════════════════════════════════
#  POST-PROCESS TRANSLATED TEXT (full pipeline)
# ═══════════════════════════════════════════════════════════════════
def _post_process_text(text):
    """
    Applies to the translated text:
    1. Fix inline dialog
    2. Fix -- → ...
    3. Rebalance/split lines
    4. Fix dialog format
    5. Final grammatical cleanups
    """
    if not text: return text
    text = _split_inline_dialogue(text)
    text = _fix_double_dash(text)
    
    # Rebalancing can merge 2 short lines. That's why it runs BEFORE dialog formatting.
    text = _rebalance_lines(text)
    
    # Now that we know exactly how many lines are left, we clean up orphan dashes
    text = _fix_dialog_format(text)
    
    # FINAL FIX: Turns 4 dots (or more) into 3 dots ("...." -> "...")
    text = re.sub(r'\.{4,}', '...', text)
    
    # FINAL FIX: Removes double dash translated by Gemini ("- - No" -> "- No")
    text = re.sub(r'^-\s*-\s*', '- ', text, flags=re.MULTILINE)
    
    return text

# ═══════════════════════════════════════════════════════════════════
#  TRANSLATES ONE BATCH WITH INDEX AND MERGING PROTECTIONS
# ═══════════════════════════════════════════════════════════════════
def translate_one_batch(batch, target_lang, all_keys, batch_index=0, thinking_level=None, temperature=None):
    to_translate = {}
    cleaned_count = 0

    for b_id, _timing, text in batch:
        clean = re.sub(r'<[^>]*>', '', text).strip()
        if not clean: clean = text.strip()
        original = clean
        
        # Pre-translation processing
        clean = _clean_hi_text(clean)
        clean = _split_inline_dialogue(clean)
        clean = _fix_dialog_format(clean)
        clean = _fix_double_dash(clean)
        clean = _clean_interjections(clean, is_translated=False)

        # ---- ADD THESE TWO LINES HERE ----
        # Transform lines into empty text if they contain STRICTLY musical notes or ellipses
        if re.fullmatch(r'[♪\s]+', clean) or re.fullmatch(r'[.\s]+', clean):
            clean = ""
        # ----------------------------------------

        if clean != original:
            cleaned_count += 1
            _log_debug(f"  Pre-cleaned [{b_id}]: '{original}' → '{clean}'")

        if not clean or clean.strip() == '': 
            clean = '(nothing)'
            
        to_translate[b_id] = clean

    if cleaned_count > 0:
        _log_info(f"Pre-cleaned {cleaned_count} texts before translation.")

    _gemini_slow_mode = (_ACTIVE_PROVIDER == 'gemini' and _gemini_slow_fallback_enabled)
    if _gemini_slow_mode:
        _activate_lite_fallback_if_exhausted(all_keys)
        models_to_use = (list(_gemini_fallback_models) if _gemini_in_fallback
                         else [_gemini_primary_model])
        batch_timeout = FIRST_BATCH_TIMEOUT if batch_index == 0 else API_TIMEOUT
        _log_debug(f"Gemini models: {models_to_use} (lite_fallback={_gemini_in_fallback}), "
                   f"batch_index={batch_index}")
    elif batch_index == 0:
        models_to_use = MODEL_PREFERAT if _ACTIVE_PROVIDER == 'groq' else [FIRST_BATCH_MODEL]
        batch_timeout = FIRST_BATCH_TIMEOUT
        _log_info(f"First batch: model={models_to_use[0]}, timeout={FIRST_BATCH_TIMEOUT}s")
    else:
        models_to_use = MODEL_PREFERAT
        batch_timeout = SUBMAKER_TIMEOUT if _ACTIVE_PROVIDER == 'submaker' else API_TIMEOUT

    if _ACTIVE_PROVIDER == 'groq' and len(models_to_use) > 1:
        models_to_use = sorted(models_to_use,
                               key=lambda m: _groq_wait_seconds(m, _groq_estimate_tokens(len(to_translate), m)))

    _but_retry_count = 0
    _untrans_retry_count = 0
    for key_idx, current_key in enumerate(all_keys):
        if _is_blocked(current_key): continue
        if _gemini_slow_mode and all(_gemini_key_exhausted(m, current_key) for m in models_to_use):
            _log_debug(f"Key {key_idx+1}/{len(all_keys)} ...{current_key[-4:]} exhausted on "
                       f"all quota groups of {'/'.join(models_to_use)} today, skipping")
            continue
        _log_debug(f"Trying key {key_idx+1}/{len(all_keys)}: ...{current_key[-4:]}")
        _key_429_groups = set()

        for model_idx, current_model in enumerate(models_to_use):
            if _gemini_slow_mode:
                _cur_group = _gemini_quota_group(current_model)
                if _gemini_key_exhausted(current_model, current_key):
                    _log_debug(f"  Key ...{current_key[-4:]} quota group {_cur_group} exhausted today, "
                               f"skipping {current_model}")
                    continue
                if _cur_group in _key_429_groups:
                    _log_debug(f"  Quota group {_cur_group} already returned 429 for key "
                               f"...{current_key[-4:]} in this attempt; skipping {current_model}")
                    continue
            if _ACTIVE_PROVIDER == 'openrouter':
                result, err_code = translate_openrouter(
                    to_translate, target_lang, current_key,
                    current_model, timeout=batch_timeout,
                    temperature=temperature
                )
            elif _ACTIVE_PROVIDER == 'submaker':
                result, err_code = translate_submaker(
                    to_translate, target_lang, current_key,
                    current_model, timeout=batch_timeout
                )
            elif _ACTIVE_PROVIDER == 'groq':
                result, err_code = translate_groq(
                    to_translate, target_lang, current_key,
                    current_model, timeout=batch_timeout
                )
            elif _ACTIVE_PROVIDER == 'openai':
                result, err_code = translate_openai_direct(
                    to_translate, target_lang, current_key,
                    current_model, timeout=batch_timeout, temperature=temperature
                )
            elif _ACTIVE_PROVIDER == 'claude':
                result, err_code = translate_claude_direct(
                    to_translate, target_lang, current_key,
                    current_model, timeout=batch_timeout
                )
            else:
                result, err_code = translate_gemini(
                    to_translate, target_lang, current_key,
                    current_model, timeout=batch_timeout,
                    thinking_level=thinking_level,
                    temperature=temperature
                )

            if err_code == -1:
                _log_info("Player stopped, aborting batch.")
                return None, "ABORT"

            if err_code == "TRUNCATED":
                # Output hit max_tokens: split the batch and retry each half (smaller output).
                if len(batch) > 10:
                    mid = len(batch) // 2
                    _log_warn(f"{_engine_label()} truncated {len(batch)} lines -> splitting into {mid} + {len(batch) - mid}")
                    c1, m1 = translate_one_batch(batch[:mid], target_lang, all_keys, batch_index=batch_index,
                                                 thinking_level=thinking_level, temperature=temperature)
                    c2, m2 = translate_one_batch(batch[mid:], target_lang, all_keys, batch_index=batch_index,
                                                 thinking_level=thinking_level, temperature=temperature)
                    if c1 and c2:
                        return c1 + c2, (m2 or m1)
                    _log_error("OpenRouter split batch failed on one half.")
                    return None, ""
                _log_warn(f"OpenRouter truncated a {len(batch)}-line batch (cannot split further).")
                continue

            if result is not None:
                sent_count = len(to_translate)
                
                # PROTECTION 1: Index Integrity Validation
                sent_indices = set(str(bid) for bid in to_translate.keys())
                received_indices = set(str(item) for item in result.keys())

                diff_missing = sent_indices - received_indices
                diff_extra = received_indices - sent_indices

                if diff_missing:
                    _log_warn(f"MISSING indices: {diff_missing}. RETRYING.")
                    continue
                elif diff_extra:
                    # The model answered lines that were not sent (e.g. gpt-oss-20b continuing
                    # past the batch): its numbering is off, so the whole batch can be shifted.
                    _log_warn(f"Extra indices detected: {sorted(diff_extra)[:10]}. RETRY.")
                    continue

                # PROTECTION 2: EXACT logic from the Windows script
                validation_failed = False
                for b_id, orig_text in to_translate.items():
                    trans_text = result.get(str(b_id), "").strip()
                    orig_is_nothing = orig_text.lower() == "(nothing)"
                    trans_is_nothing = trans_text.lower() in ["(nothing)", "(nimic)", "[nothing]", ""] # I ADDED EMPTY STRING "" HERE TOO

                    # Check 1: False (nothing) - INTELLIGENT
                    if not orig_is_nothing and trans_is_nothing:
                        # If the original is under 10 chars (probably an exclamation/name), allow it to be empty
                        if len(orig_text.strip()) > 10:
                            _log_warn(f"FALSE (nothing) at index {b_id}. Orig: '{orig_text[:20]}'. RETRY.")
                            validation_failed = True
                            break
                        else:
                            _log_debug(f"FALSE (nothing) tolerated at index {b_id} (Short text: '{orig_text}')")
                    
                    # Check 2: Merge Suspected
                    if not orig_is_nothing and not trans_is_nothing:
                        orig_len = len(orig_text)
                        trans_len = len(trans_text)
                        
                        if orig_len >= 15:
                            ratio = trans_len / orig_len if orig_len > 0 else 0
                            # If the translation is >2.2x longer and has over 70 chars
                            if ratio > 2.2 and trans_len > 70:
                                orig_newlines = orig_text.count('\n')
                                trans_newlines = trans_text.count('\n')
                                # If it also added new lines, it's clearly a merge
                                if trans_newlines > orig_newlines:
                                    _log_warn(f"MERGE SUSPECTED at index {b_id}. "
                                              f"Orig: {orig_len} chars -> Trans: {trans_len} chars. RETRY.")
                                    validation_failed = True
                                    break

# Check 3: Untranslated text detection (source == translation)
                    if not orig_is_nothing and not trans_is_nothing:
                        orig_stripped = orig_text.strip()
                        trans_stripped = trans_text.strip()
                        if trans_stripped == orig_stripped and len(orig_stripped) > 20:
                            # Exempt: all words start with uppercase = proper nouns
                            words_check = re.findall(r'[A-Za-z\u00C0-\u024F]+', orig_stripped)
                            all_proper = words_check and all(w[0].isupper() for w in words_check)
                            if not all_proper:
                                if _untrans_retry_count < 2:
                                    _untrans_retry_count += 1
                                    _log_warn(f"UNTRANSLATED [{b_id}]: '{orig_text[:40]}'. Retry {_untrans_retry_count}/2.")
                                    validation_failed = True
                                    break
                                else:
                                    _log_warn(f"UNTRANSLATED [{b_id}] after 2 retries — passing through.")
                            else:
                                _log_debug(f"Check 3 exempt (proper nouns) [{b_id}]: '{orig_text[:30]}'")

# Check 4 (RO only): "But" la inceput de fraza → max 2 retry-uri
                    if target_lang == 'ro' and not orig_is_nothing and not trans_is_nothing:
                        clean_start = re.sub(r'^[\s\-♪]+', '', trans_text)
                        clean_start = re.sub(r'^(?:<[^>]+>\s*)+', '', clean_start)
                        if re.match(r'^But\b', clean_start, re.IGNORECASE):
                            if _but_retry_count < 2:
                                _but_retry_count += 1
                                _log_warn(f"'But' in RO [{b_id}]: '{trans_text[:40]}'. Retry {_but_retry_count}/2.")
                                validation_failed = True
                                break
                            else:
                                _log_warn(f"'But' la [{b_id}] dupa 2 retry-uri — lasam sa treaca.")

                if validation_failed:
                    continue

                _log_debug(f"Translation fully validated: {len(result)}/{sent_count}")
                chunk = ""
                for b_id, timing, original_srt_text in batch:
                    sent_text = to_translate.get(b_id, "")

                    if sent_text == "(nothing)":
                        tr = ""
                    else:
                        tr = result.get(str(b_id), "")
                        
                        # Prevents Gemini from adding multiple empty lines that break the SRT file
                        tr = re.sub(r'\n{2,}', '\n', tr)

                        clean_tr = tr.strip().lower()
                        if clean_tr in ["(nothing)", "(nimic)", "[nothing]", "[nimic]"]:
                            tr = ""

                    if tr:
                        tr = _clean_hi_text(tr)
                        tr = _clean_interjections(tr, is_translated=True)

                    if tr:
                        tr = _post_process_text(tr)
                        tr = _restore_formatting(original_srt_text, tr)

                    chunk += f"{b_id}\n{timing}\n{tr}\n\n"

                if _gemini_slow_mode:
                    _gemini_record_success(current_model, current_key)
                return chunk, current_model

            if err_code in (401, 403):
                if _ACTIVE_PROVIDER == 'openrouter' and err_code == 403:
                    # OpenRouter 403 = content moderation / provider or model restriction, not a bad key.
                    # Never blacklist the key for the whole run because of one flagged batch.
                    if model_idx + 1 < len(models_to_use):
                        _log_warn(f"403 (forbidden/moderation) on {current_model} ...{current_key[-4:]}, trying next model")
                        time.sleep(2)
                        continue
                    _log_warn(f"403 (forbidden/moderation) on {current_model} ...{current_key[-4:]}, batch skipped")
                    return None, "NO_RETRY"
                _block_key(current_key, "OpenRouter 401 (invalid key)" if _ACTIVE_PROVIDER == 'openrouter' else "")
                break
            elif err_code == 402:
                if _ACTIVE_PROVIDER == 'openrouter' and 'in_flight' in (_last_or_error_reason or '').lower():
                    # OpenRouter reserves credits for max_tokens while a request is in flight.
                    # Usually transient (wait and retry); after 3 tries in a row it means the
                    # remaining credit is too low for any request, so stop retrying this key.
                    global _or_inflight_count, _or_max_tokens_cap
                    _or_inflight_count += 1
                    if _or_inflight_count >= 3:
                        _log_warn(f"402 in-flight budget exhausted 3 times on ...{current_key[-4:]} -> low credits")
                        _block_key(current_key, "OpenRouter 402 (low credits / in-flight budget)")
                        break
                    if _or_max_tokens_cap > 1024:
                        _or_max_tokens_cap = max(1024, _or_max_tokens_cap // 2)
                    _log_warn(f"402 in-flight budget exhausted on ...{current_key[-4:]} ({_last_or_error_reason}); "
                              f"retry {_or_inflight_count}/3 later with max_tokens cap {_or_max_tokens_cap}")
                    time.sleep(3)
                    break
                _log_warn(f"402 (no credit) on ...{current_key[-4:]}")
                _block_key(current_key, "OpenRouter 402 (insufficient credits)" if _ACTIVE_PROVIDER == 'openrouter' else "")
                break
            elif err_code == 429:
                if _gemini_slow_mode:
                    _gemini_record_429(current_model, current_key)
                    # Shared quota: skip the rest of this quota group for this key,
                    # but still allow a model from a different quota group (2.5-lite).
                    _key_429_groups.add(_gemini_quota_group(current_model))
                    if model_idx + 1 < len(models_to_use):
                        continue
                    break
                _log_warn(f"429 (quota/rate limit) on ...{current_key[-4:]}")
                if _ACTIVE_PROVIDER == 'openrouter':
                    if model_idx + 1 < len(models_to_use):
                        time.sleep(2)
                        continue
                    # last model: let the outer loop wait and retry instead of switching
                    break
                if _ACTIVE_PROVIDER == 'submaker':
                    break
                if _ACTIVE_PROVIDER == 'groq':
                    if model_idx + 1 < len(models_to_use):
                        _log_warn(f"Groq 429 on {current_model} ...{current_key[-4:]} (retry_after={_last_retry_after}); "
                                  f"switching to {models_to_use[model_idx + 1]}")
                        continue
                    break
                time.sleep(PAUZA_DUPA_EROARE)
                break
            elif err_code in (503, 504):
                _log_debug(f"  {err_code} on {current_model}, different model")
                time.sleep(PAUZA_DUPA_EROARE)
                continue
            elif err_code == 404:
                _log_debug(f"  404 on {current_model}, different model")
                continue
            else:
                _log_debug(f"  Error {err_code}, different model")
                if _ACTIVE_PROVIDER == 'groq' and err_code == 400:
                    continue
                time.sleep(PAUZA_DUPA_EROARE)
                continue

    if _gemini_slow_mode and _activate_lite_fallback_if_exhausted(all_keys):
        return translate_one_batch(
            batch, target_lang, all_keys, batch_index=batch_index,
            thinking_level=thinking_level, temperature=temperature)
    _log_error("All keys/models exhausted!")
    return None, ""


# ═══════════════════════════════════════════════════════════════════
#  BUILD VALID SRT
# ═══════════════════════════════════════════════════════════════════
def _build_srt_from_chunks(all_chunks):
    full_srt = ""
    counter = 1

    # Non-Gemini engines keep empty blocks (a space) so every source block keeps its timing slot;
    # Gemini keeps its original behaviour (empty blocks dropped).
    keep_empty = (_ACTIVE_PROVIDER != 'gemini')
    for chunk_idx, chunk in enumerate(all_chunks):
        entries = parse_srt(chunk, keep_empty=keep_empty)
        _log_debug(f"Chunk {chunk_idx+1}: {len(entries)} entries")
        for _bid, timing, text in entries:
            shown = text if text else " "
            full_srt += f"{counter}\r\n{timing}\r\n{shown}\r\n\r\n"
            counter += 1

    _log_debug(f"Total SRT: {counter-1} blocks, {len(full_srt)} characters")
    return full_srt, counter - 1


# ═══════════════════════════════════════════════════════════════════
#  ADJUST DURATIONS (V1.0 Windows logic adapted for standard Kodi library)
# ═══════════════════════════════════════════════════════════════════
from datetime import timedelta

def parse_time(time_str):
    h, m, s_ms = time_str.split(':')
    s, ms = s_ms.split(',')
    return timedelta(hours=int(h), minutes=int(m), seconds=int(s), milliseconds=int(ms))

def format_time(td):
    total_seconds = int(td.total_seconds())
    ms = int(td.microseconds / 1000)
    h = total_seconds // 3600
    m = (total_seconds % 3600) // 60
    s = total_seconds % 60
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

def enforce_min_subtitle_gap(parsed_blocks):
    min_gap = timedelta(milliseconds=50)
    adjusted = 0
    skipped = 0
    for i in range(len(parsed_blocks) - 1):
        curr = parsed_blocks[i]
        nxt = parsed_blocks[i + 1]
        if nxt['start'] - curr['end'] < min_gap:
            new_end = nxt['start'] - min_gap
            if new_end <= curr['start']:
                skipped += 1
                continue
            curr['end'] = new_end
            adjusted += 1
    return adjusted, skipped

def adjust_srt_durations(srt_content):
    # Normalize newlines
    srt_content = srt_content.replace('\r\n', '\n').replace('\r', '\n').replace('\x00', '').strip()
    if not srt_content:
         return ""
         
    # Regex to split blocks
    pattern = re.compile(
        r'(\d+)\n'
        r'(\d{2}:\d{2}:\d{2},\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2},\d{3})\n'
        r'(.*?)(?=\n\n|\Z)',
        re.DOTALL
    )
    
    parsed_blocks = []
    for match in pattern.finditer(srt_content + '\n\n'):
        bid = int(match.group(1))
        start_str = match.group(2)
        end_str = match.group(3)
        text = match.group(4).strip()
        
        parsed_blocks.append({
            'index': bid,
            'start': parse_time(start_str),
            'end': parse_time(end_str),
            'content': text
        })
        
    if not parsed_blocks:
        return srt_content

    READING_SPEED = 14
    MIN_DUR_MS = 1000
    MAX_DUR_MS = 10000
    
    for i, sub in enumerate(parsed_blocks):
        original_dur = int((sub['end'] - sub['start']).total_seconds() * 1000)
        clean_text = sub['content'].strip().lower()
        chars = 0 if clean_text == "(nothing)" else len(re.sub(r'<.*?>|♪|\n', '', sub['content']))
        ideal_dur = max(MIN_DUR_MS, int((chars / READING_SPEED) * 1000))
        
        if original_dur < ideal_dur:
            new_end = sub['start'] + timedelta(milliseconds=ideal_dur)
            if i < len(parsed_blocks) - 1 and parsed_blocks[i + 1]['start'] > sub['start'] and new_end >= parsed_blocks[i + 1]['start']:
                new_end = parsed_blocks[i + 1]['start'] - timedelta(milliseconds=41)
            sub['end'] = min(new_end, sub['start'] + timedelta(milliseconds=MAX_DUR_MS))

    enforce_min_subtitle_gap(parsed_blocks)

    rebuilt_srt = ""
    for sub in parsed_blocks:
        start_str = format_time(sub['start'])
        end_str = format_time(sub['end'])
        rebuilt_srt += f"{sub['index']}\r\n{start_str} --> {end_str}\r\n{sub['content']}\r\n\n"
        
    return rebuilt_srt

# ═══════════════════════════════════════════════════════════════════
#  WRITE SRT + ACTIVATE
# ═══════════════════════════════════════════════════════════════════
def _write_and_activate(output_path, all_chunks, target_lang="ro", activate=True, is_final=False, activate_path=None):
    # CRITICAL KODI CRASH PROTECTION: Do nothing if the movie stopped
    if not _player_has_media():
        return False

    srt_content, total_blocks = _build_srt_from_chunks(all_chunks)

    if total_blocks == 0:
        _log_error("Built SRT is empty!")
        return False

    # Gemini keeps its reading-speed duration adjustment (unchanged, tuned for Gemini);
    # the other engines (Groq, OpenRouter, OpenAI, Claude, SubMaker) keep the source timings exactly.
    if is_final and _ACTIVE_PROVIDER == 'gemini':
        _log_info("--- Adjusting subtitle durations (final) ---")
        try:
            srt_content = adjust_srt_durations(srt_content)
            _log_info("✓ Durations adjusted successfully.")
        except Exception as e:
            _log_error(f"Error adjusting durations: {e}")

    srt_content = repair_mojibake(srt_content)
    raw_bytes = srt_content.encode('utf-8')

    try:
        fh = xbmcvfs.File(output_path, 'wb')
        fh.write(raw_bytes)
        fh.close()
    except Exception as e:
        _log_error(f"VFS SRT write error: {e}")
        try:
            with open(output_path, 'wb') as f:
                f.write(raw_bytes)
        except Exception as e2:
            _log_error(f"Fallback write failed: {e2}")
            return False

    try:
        size = os.path.getsize(output_path)
        _log_info(f"SRT written OK ({size} bytes, {total_blocks} blocks)")
    except Exception: pass

    # WE ONLY ACTIVATE IN PLAYER IF ACTIVATE=TRUE (avoids Libass crash)
    if activate:
        try:
            # Passive check before interacting with Kodi C++
            if xbmc.getCondVisibility('Player.HasVideo'):
                temp_dir = xbmcvfs.translatePath('special://temp/substudio_subs/')
                if not xbmcvfs.exists(temp_dir):
                    xbmcvfs.mkdirs(temp_dir)
                    
                if activate_path:
                    temp_sub = activate_path
                    folder = os.path.dirname(temp_sub)
                    if folder and not xbmcvfs.exists(folder):
                        xbmcvfs.mkdirs(folder)
                else:
                    timestamp = int(time.time())
                    unique_folder = os.path.join(temp_dir, f"gemini_{timestamp}")
                    xbmcvfs.mkdirs(unique_folder)
                    temp_sub = os.path.join(unique_folder, os.path.basename(output_path))

                try:
                    f_temp = xbmcvfs.File(temp_sub, 'wb')
                    f_temp.write(raw_bytes)
                    f_temp.close()
                except Exception:
                    with open(temp_sub, 'wb') as f_temp:
                        f_temp.write(raw_bytes)

                # Reusing the same path for every batch makes Kodi reload the
                # updated SRT in place, without adding duplicate SRT entries.
                xbmc.Player().setSubtitles(temp_sub)
                _log_info("Translated subtitle activated in player.")
        except Exception as e:
            _log_debug(f"Subtitle was not activated (player stopped in the meantime): {e}")

    return True


# ═══════════════════════════════════════════════════════════════════
#  CREATE BATCHES
# ═══════════════════════════════════════════════════════════════════
def _make_batches(blocks):
    batches = []
    if len(blocks) <= FIRST_BATCH_SIZE:
        batches.append(blocks)
    else:
        batches.append(blocks[:FIRST_BATCH_SIZE])
        rest = blocks[FIRST_BATCH_SIZE:]
        for i in range(0, len(rest), NEXT_BATCH_SIZE):
            batches.append(rest[i:i + NEXT_BATCH_SIZE])
    return batches


# ═══════════════════════════════════════════════════════════════════
#  GENERATE TRANSLATED FILE NAME
# ═══════════════════════════════════════════════════════════════════
def _make_output_name(original_name, target_lang, suffix=""):
    base, ext = os.path.splitext(original_name)
    base = re.sub(r'\.[a-z]{2,3}$', '', base, flags=re.IGNORECASE)
    if suffix:
        return f"{base}.{suffix}.{target_lang}{ext}"
    return f"{base}.{target_lang}{ext}"


def _save_translation(output_path, output_name, sub_addon_id, notify=True):
    """Copies the COMPLETE translation to 'Translated Subtitles' + updates index."""
    try:
        _addon = xbmcaddon.Addon(sub_addon_id)
        if _addon.getSetting('save_translations') != 'true':
            _log_debug("Permanent save disabled.")
            return

        profile = xbmcvfs.translatePath(
            f'special://profile/addon_data/{sub_addon_id}/')
        saved_dir = os.path.join(profile, 'Translated Subtitles')

        if not xbmcvfs.exists(saved_dir + os.sep):
            xbmcvfs.mkdirs(saved_dir + os.sep)

        saved_path = os.path.join(saved_dir, output_name)

        success = xbmcvfs.copy(output_path, saved_path)
        if not success:
            try:
                with open(output_path, 'rb') as src:
                    data = src.read()
                with open(saved_path, 'wb') as dst:
                    dst.write(data)
            except Exception as e2:
                _log_error(f"Fallback save failed: {e2}")
                return

        _log_info(f"Translation saved: {output_name}")

        # ── Index with IMDB/TMDB + complete flag ───────────────────
        try:
            # Extract IDs, ignore missing labels that return the label name itself
            def _clean_id(value):
                value = str(value or '').strip()
                if value in ('None', '0', '') or value.startswith('VideoPlayer.') or value.startswith('ListItem.'):
                    return ''
                return value
            imdb_id = _clean_id(xbmc.getInfoLabel("VideoPlayer.IMDBNumber")) or _clean_id(xbmc.getInfoLabel("ListItem.Property(imdb_id)"))
            tmdb_id = _clean_id(xbmc.getInfoLabel("VideoPlayer.TMDbId")) or _clean_id(xbmc.getInfoLabel("ListItem.Property(tmdb_id)")) or _clean_id(xbmc.getInfoLabel("Window(10000).Property(tmdb_id)"))
            try:
                _home = xbmcgui.Window(10000)
                if not imdb_id:
                    imdb_id = _clean_id(_home.getProperty('IMDb')) or _clean_id(_home.getProperty('imdb_id'))
                if not tmdb_id:
                    tmdb_id = _clean_id(_home.getProperty('TMDb')) or _clean_id(_home.getProperty('tmdb_id'))
            except Exception:
                pass
            if imdb_id and not imdb_id.startswith('tt') and imdb_id.isdigit():
                imdb_id = 'tt%s' % imdb_id
            video_title = xbmc.getInfoLabel("VideoPlayer.TVShowTitle") or xbmc.getInfoLabel("VideoPlayer.OriginalTitle") or xbmc.getInfoLabel("VideoPlayer.Title") or ""
            video_year = xbmc.getInfoLabel("VideoPlayer.Year") or ""
            
            # Season and episode are mandatory
            season = xbmc.getInfoLabel("VideoPlayer.Season") or ""
            episode = xbmc.getInfoLabel("VideoPlayer.Episode") or ""

            index_path = os.path.join(saved_dir, 'index.json')

            index = {}
            if xbmcvfs.exists(index_path):
                try:
                    fh = xbmcvfs.File(index_path)
                    raw = fh.read()
                    fh.close()
                    if raw:
                        if isinstance(raw, bytes):
                            raw = raw.decode('utf-8', errors='replace')
                        index = json.loads(raw)
                except Exception:
                    index = {}

            index[output_name] = {
                'imdb': imdb_id,
                'tmdb': tmdb_id,
                'title': video_title,
                'year': video_year,
                'season': season,
                'episode': episode,
                'file': output_name,
                'complete': True,
                'saved': time.strftime('%Y-%m-%d %H:%M'),
            }

            index_data = json.dumps(index, ensure_ascii=False, indent=2)
            try:
                fh = xbmcvfs.File(index_path, 'w')
                fh.write(index_data.encode('utf-8') if isinstance(index_data, str) else index_data)
                fh.close()
            except Exception:
                with open(index_path, 'w', encoding='utf-8') as f:
                    f.write(index_data)

            _log_info(f"Index: {output_name} → imdb={imdb_id}, tmdb={tmdb_id}, S{season}E{episode}")

        except Exception as e:
            _log_warn(f"Index update failed (non-fatal): {e}")

        if notify:
            _notify(f'[B][COLOR lime]Saved permanently: [COLOR orange]{output_name}[/COLOR][/B]', duration=3000)

    except Exception as e:
        _log_error(f"Permanent save error: {e}")


# ═══════════════════════════════════════════════════════════════════
#  MAIN FUNCTION
# ═══════════════════════════════════════════════════════════════════
def _prep_batch_texts(batch):
    to_translate = {}
    cleaned_count = 0
    for b_id, _timing, text in batch:
        clean = re.sub(r'<[^>]*>', '', text).strip()
        if not clean:
            clean = text.strip()
        original = clean
        clean = _clean_hi_text(clean)
        clean = _split_inline_dialogue(clean)
        clean = _fix_dialog_format(clean)
        clean = _fix_double_dash(clean)
        clean = _clean_interjections(clean, is_translated=False)
        if re.fullmatch(r'[♪\s]+', clean) or re.fullmatch(r'[.\s]+', clean):
            clean = ""
        if clean != original:
            cleaned_count += 1
            _log_debug(f"  Pre-cleaned [{b_id}]: '{original}' → '{clean}'")
        if not clean or clean.strip() == '':
            clean = '(nothing)'
        to_translate[b_id] = clean
    if cleaned_count > 0:
        _log_info(f"Pre-cleaned {cleaned_count} texts before translation.")
    return to_translate


def _build_batch_chunk(batch, to_translate, result):
    chunk = ""
    for b_id, timing, original_srt_text in batch:
        sent_text = to_translate.get(b_id, "")
        if sent_text == "(nothing)":
            tr = ""
        else:
            tr = result.get(str(b_id), "")
            tr = re.sub(r'\n{2,}', '\n', tr)
            clean_tr = tr.strip().lower()
            if clean_tr in ["(nothing)", "(nimic)", "[nothing]", "[nimic]"]:
                tr = ""
        if tr:
            tr = _clean_hi_text(tr)
            tr = _clean_interjections(tr, is_translated=True)
        if tr:
            tr = _post_process_text(tr)
            tr = _restore_formatting(original_srt_text, tr)
        chunk += f"{b_id}\n{timing}\n{tr}\n\n"
    return chunk


def _build_empty_chunk(batch):
    chunk = ""
    for b_id, timing, _text in batch:
        chunk += f"{b_id}\n{timing}\n \n\n"
    return chunk


def _run_nuvio_robot(provider, sub_addon_id, target_lang, blocks, total_lines, profile_path,
                     output_path, output_name, active_sub_path, all_keys,
                     thinking_level, temperature, robot_idx):
    """Nuvio-style translation run (OpenRouter / OpenAI direct / Claude direct).

    Small batches (20 first, then 50 max), strict line check, the batch is halved on a bad answer,
    and a model chain with per-model rest on 429/5xx. A single bad line is left empty and the run goes on.
    """
    global _last_or_error_body, _last_retry_after
    label = _engine_label()
    _LANG_NAME = {"ro": "Romanian", "en": "English", "es": "Spanish", "fr": "French", "de": "German",
                  "it": "Italian", "hu": "Hungarian", "pt": "Portuguese", "ru": "Russian", "tr": "Turkish",
                  "bg": "Bulgarian", "el": "Greek", "pl": "Polish", "cs": "Czech", "nl": "Dutch",
                  "id": "Indonesian", "ar": "Arabic"}
    lang_display = _LANG_NAME.get(target_lang, target_lang.upper())
    models = list(MODEL_PREFERAT) or ["openai/gpt-6-luna"]
    first_size = 20
    max_size = 50
    _log_info(f"{label} run: models={models}, first batch={first_size}, max batch={max_size}")
    _notify(f'[B][COLOR orange]{lang_display}[/COLOR][/B]: [B][COLOR yellow]{total_lines}[/COLOR][/B] lines, '
            f'[B][COLOR lime]{len(models)} model(s)[/COLOR][/B]')

    pDialog = xbmcgui.DialogProgressBG()
    pDialog.create(ADDON_NAME, f'Translating → [B][COLOR orange]{lang_display}[/COLOR][/B]')

    start_time = time.time()
    all_chunks = []
    pos = 0
    size = first_size
    model_index = 0
    key_index = 0
    rest_until = {}
    busy_in_row = 0
    busy_total = 0
    switch_after = 2 if provider == 'openrouter' else 4   # Nuvio: OpenRouter tries once more, others 4
    failures_in_row = 0
    skipped_lines = 0
    first_done = False
    player_stopped = False
    stop_reason = ""
    MODEL_REFUSALS = ("not found", "does not exist", "decommissioned", "deprecated", "no longer",
                      "not supported", "does not have access", "do not have access", "not available",
                      "model_not_found", "not allowed to use")

    def _model_refused(body):
        b = (body or "").lower()
        return "model" in b and "api key" not in b and any(x in b for x in MODEL_REFUSALS)

    try:
        while pos < len(blocks):
            if not _player_has_media():
                player_stopped = True
                _log_info("Player stopped completely, stopping translation.")
                break
            now = time.time()
            usable = [m for m in models[model_index:] if rest_until.get(m, 0.0) <= now]
            if not usable:
                waits = [rest_until.get(m, 0.0) - now for m in models[model_index:]]
                wait = max(1.0, min(60.0, min(waits) if waits else 1.0))
                _log_debug(f"{label}: all models resting, waiting {int(wait + 0.999)}s")
                end = time.time() + wait
                while time.time() < end:
                    if not _player_has_media():
                        player_stopped = True
                        break
                    time.sleep(0.5)
                if player_stopped:
                    break
                continue

            model = usable[0]
            batch = blocks[pos:pos + size]
            batch_size = len(batch)
            _log_info(f"Batch {pos + 1}-{pos + batch_size}/{total_lines} ({batch_size} lines) model={model}...")
            to_translate = _prep_batch_texts(batch)
            batch_start = time.time()
            try:
                if provider == 'openrouter':
                    result, err_code = translate_openrouter(
                        to_translate, target_lang, all_keys[key_index % len(all_keys)], model,
                        timeout=FIRST_BATCH_TIMEOUT, temperature=temperature)
                elif provider == 'openai':
                    result, err_code = translate_openai_direct(
                        to_translate, target_lang, all_keys[key_index % len(all_keys)], model,
                        timeout=FIRST_BATCH_TIMEOUT, temperature=temperature)
                else:
                    result, err_code = translate_claude_direct(
                        to_translate, target_lang, all_keys[key_index % len(all_keys)], model,
                        timeout=FIRST_BATCH_TIMEOUT)
            except Exception as exc:
                _log_error(f"{label} call error: {type(exc).__name__}: {exc}")
                result, err_code = None, 0

            if err_code == -1:
                player_stopped = True
                break

            # ---------- success ----------
            if result is not None:
                sent = set(str(b) for b in to_translate.keys())
                got = set(str(k) for k in result.keys())
                missing = sent - got
                extra = got - sent
                bad = bool(missing)
                if missing:
                    _log_warn(f"{label} missing indices: {sorted(missing)[:8]} -> bad answer")
                if extra:
                    _log_warn(f"{label} extra indices: {sorted(extra)[:8]} -> bad answer")
                    bad = True
                    for e in extra:
                        result.pop(e, None)
                if not bad:
                    seen_text = {}
                    for b_id, _timing, orig in batch:
                        src = to_translate.get(b_id, "")
                        tr = str(result.get(str(b_id), "") or "").strip()
                        if src != "(nothing)" and len(src.strip()) > 10 and tr.lower() in ("", "(nothing)", "(nimic)", "[nothing]", "[nimic]"):
                            _log_warn(f"Empty translation at {b_id} -> bad answer")
                            bad = True
                            break
                        if len(tr) >= 20:
                            norm_tr = re.sub(r"\s+", " ", tr.lower())
                            norm_src = re.sub(r"\s+", " ", orig.lower())
                            prev = seen_text.get(norm_tr)
                            if prev is not None and prev != norm_src:
                                _log_warn(f"Repeated translation across different lines at {b_id} -> bad answer")
                                bad = True
                                break
                            seen_text[norm_tr] = norm_src
                if not bad:
                    all_chunks.append(_build_batch_chunk(batch, to_translate, result))
                    pos += batch_size
                    failures_in_row = 0
                    busy_in_row = 0
                    busy_total = 0
                    size = min(max_size, size * 2)
                    ms = int((time.time() - batch_start) * 1000)
                    _log_info(f"Batch OK: {batch_size} lines, model={model}, {ms} ms")
                    ok = _write_and_activate(output_path, all_chunks, target_lang,
                                             activate=True, activate_path=active_sub_path)
                    if not first_done and ok:
                        first_done = True
                        _notify(f'First [B][COLOR yellow]{batch_size}[/COLOR][/B] lines translated '
                                f'[B][COLOR lime]({int(time.time() - start_time)}s)[/COLOR][/B]!')
                    pDialog.update(int(pos * 100 / max(1, total_lines)), ADDON_NAME,
                                   f'{pos}/{total_lines} | {model} | {size} lines/batch')
                    if pos < len(blocks):
                        for _ in range(2):
                            if not _player_has_media():
                                player_stopped = True
                                break
                            time.sleep(1)
                    continue
                err_code = "BAD_ANSWER"

            # ---------- bad answer / truncation: halve the batch ----------
            if err_code in ("BAD_ANSWER", "TRUNCATED") or (result is None and err_code == 0):
                failures_in_row += 1
                if failures_in_row >= 8:
                    _log_error(f"{label}: too many bad answers in a row, stopping.")
                    stop_reason = "FAILING"
                    break
                if batch_size > 1:
                    new_size = max(1, batch_size // 2)
                    _log_warn(f"{label} bad answer ({batch_size} lines) -> retrying with {new_size} lines")
                    size = new_size
                else:
                    _log_warn(f"{label} line {batch[0][0]} could not be translated -> left empty")
                    all_chunks.append(_build_empty_chunk(batch))
                    skipped_lines += 1
                    pos += 1
                    failures_in_row = 0
                continue

            # ---------- HTTP errors ----------
            code = err_code
            body = _last_or_error_body or ""
            low = body.lower()
            if code == 400 and ('api_key_invalid' in low or 'api key not valid' in low or 'incorrect api key' in low):
                if key_index + 1 < len(all_keys):
                    key_index += 1
                    _log_warn(f"{label} 400 invalid API key, trying next key")
                    continue
                stop_reason = "BAD_KEY"
                _log_error(f"{label}: API key invalid (400)")
                break
            if code == 401:
                if key_index + 1 < len(all_keys):
                    key_index += 1
                    _log_warn(f"{label} 401 on key, trying next key")
                    continue
                stop_reason = "BAD_KEY"
                _log_error(f"{label}: API key invalid (401)")
                break
            if code == 402:
                if provider == 'openrouter':
                    stop_reason = "CREDIT_LOW"
                    _log_error("OpenRouter: HTTP 402 (credit low / in-flight budget) - stopping run")
                    break
                # OpenAI / Claude 402 = billing / no credit -> next model or stop
                if model_index + 1 < len(models):
                    model_index += 1
                    _log_warn(f"{label} 402 (billing/credit) on {model}, switching to {models[model_index]}")
                    continue
                stop_reason = "OUT_OF_ALLOWANCE"
                _log_error(f"{label}: HTTP 402 (credit/billing) - stopping run")
                break
            if code == 400 and ('json' in low or 'failed_generation' in low or 'invalid_request' in low and 'model' not in low):
                # malformed JSON / bad request shape from the model -> halve the batch like a bad answer
                failures_in_row += 1
                if batch_size > 1:
                    new_size = max(1, batch_size // 2)
                    _log_warn(f"{label} 400 bad answer ({batch_size} lines) -> retrying with {new_size} lines")
                    size = new_size
                else:
                    _log_warn(f"{label} line {batch[0][0]} rejected (400) -> left empty")
                    all_chunks.append(_build_empty_chunk(batch))
                    skipped_lines += 1
                    pos += 1
                    failures_in_row = 0
                continue
            if code == 403:
                if _model_refused(low) and model_index + 1 < len(models):
                    model_index += 1
                    _log_warn(f"{label} model refused (403), switching to {models[model_index]}")
                    continue
                if key_index + 1 < len(all_keys):
                    key_index += 1
                    continue
                stop_reason = "BAD_KEY"
                _log_error(f"{label}: 403 forbidden")
                break
            if code == 404 or (code == 400 and _model_refused(low)):
                if model_index + 1 < len(models):
                    model_index += 1
                    _log_warn(f"{label} model refused ({code}), switching to {models[model_index]}")
                    continue
                stop_reason = "MODELS_REFUSED"
                _log_error(f"{label}: no usable model left")
                break
            if code == 429:
                ra = _last_retry_after or 0.0
                if not ra:
                    m = re.search(r"try again in ([0-9.]+)s", low)
                    if m:
                        try:
                            ra = float(m.group(1))
                        except Exception:
                            ra = 0.0
                per_day = any(x in low for x in ("per day", "perday", "per_day", "insufficient_quota"))
                if per_day:
                    _log_warn(f"{label} 429 daily/quota on {model}, switching model")
                    rest_until[model] = time.time() + 600
                    if model_index + 1 < len(models):
                        model_index += 1
                    else:
                        stop_reason = "OUT_OF_ALLOWANCE"
                        break
                    continue
                busy_in_row += 1
                busy_total += 1
                if busy_total >= 12:
                    stop_reason = "BUSY"
                    _log_error(f"{label}: too many busy answers in a row, stopping")
                    break
                wait = min(max(ra if ra else float(2 ** min(busy_in_row, 5)), 2.0), 60.0)
                rest_until[model] = time.time() + wait
                _log_warn(f"{label} 429 on {model}: resting {int(wait)}s (busy {busy_in_row})")
                if busy_in_row >= switch_after and model_index + 1 < len(models):
                    busy_in_row = 0
                    model_index += 1
                continue
            if code >= 500 or code == 408 or code == 0:
                busy_in_row += 1
                busy_total += 1
                if busy_total >= 12:
                    stop_reason = "BUSY"
                    _log_error(f"{label}: too many busy answers in a row, stopping")
                    break
                wait = min(60.0, 2.0 * (2 ** min(busy_in_row - 1, 5)))
                _log_warn(f"{label} error {code} on {model}: backoff {int(wait)}s")
                if busy_in_row >= switch_after and model_index + 1 < len(models):
                    busy_in_row = 0
                    model_index += 1
                else:
                    rest_until[model] = time.time() + wait
                continue
            stop_reason = "REJECTED"
            _log_error(f"{label}: request rejected ({code}) - stopping")
            break
    except Exception as exc:
        _log_error(f"CRITICAL ERROR in {label} loop: {type(exc).__name__}: {exc}")
        stop_reason = "ERROR"
    finally:
        try:
            pDialog.close()
        except Exception:
            pass
        xbmc.sleep(300)
        try:
            pDialog.close()
        except Exception:
            pass

    total_time = int(time.time() - start_time)
    minutes = total_time // 60
    seconds = total_time % 60
    complete = (pos >= len(blocks)) and skipped_lines == 0 and not player_stopped and not stop_reason

    if all_chunks:
        try:
            _write_and_activate(output_path, all_chunks, target_lang, activate=True,
                                is_final=True, activate_path=active_sub_path)
        except Exception as exc:
            _log_error(f"Final write failed: {exc}")

    if complete:
        try:
            _save_translation(output_path, output_name, sub_addon_id)
            xbmc.sleep(3200)
        except Exception as exc:
            _log_warn(f"Save failed: {exc}")
        _notify(f'[B][COLOR lime]Complete![/COLOR][/B] [B]{total_lines}[/B] lines in '
                f'[B][COLOR pink]{minutes}m{seconds}s[/COLOR][/B]', duration=5000)
    elif all_chunks:
        msg = f'[B][COLOR lime]Partially done![/COLOR][/B] {pos}/{total_lines} in {minutes}m{seconds}s'
        if skipped_lines:
            msg += f' ({skipped_lines} skipped)'
        if stop_reason:
            msg += f' [{stop_reason}]'
        _notify(msg, duration=6000)
        if stop_reason == "CREDIT_LOW":
            _notify('OpenRouter credit is too low - top up and try again.', duration=6000)
        elif stop_reason == "BAD_KEY":
            _notify('OpenRouter API key is invalid!', duration=6000)
    else:
        _notify('[B][COLOR red]Translation failed completely![/COLOR][/B]', duration=5000)

    _log_info(f"FINISHED — {pos}/{total_lines} lines, skipped={skipped_lines}, "
              f"stop={stop_reason or 'ok'}, {minutes}m{seconds}s. Complete: {complete}")
    _log_debug("═══ END TRANSLATION ═══")
    return complete


def run_translation(sub_addon_id, mode="fast", source_activate_event=None, progressive=False, result_info=None):
    global _ACTIVE_PROVIDER
    if isinstance(result_info, dict):
        result_info.setdefault('complete', False)
        result_info.setdefault('output_path', '')
        result_info.setdefault('output_name', '')
        result_info.setdefault('active_path', '')
    _ACTIVE_PROVIDER = "gemini"
    _reset_blocked()
    _reset_gemini_quota_state()
    global _last_block_reason, _last_retry_after, _last_or_error_reason, _or_inflight_count, _or_max_tokens_cap
    _last_block_reason = ""
    _last_retry_after = 0.0
    _last_or_error_reason = ""
    _or_inflight_count = 0
    _or_max_tokens_cap = 16000
    # Wait for service.py's delayed activation of the original SRT so it
    # cannot override the first translated batch in the player.
    if source_activate_event is not None:
        try:
            source_activate_event.wait(2.0)
        except Exception:
            pass

    try:
        _addon = xbmcaddon.Addon(sub_addon_id)
    except Exception as e:
        _log_error(f"Cannot access addon {sub_addon_id}: {e}")
        return

    # --- DEFINE ENGINES AND BATCH SIZES DYNAMICALLY ---
    global MODEL_PREFERAT, FIRST_BATCH_MODEL, FIRST_BATCH_TIMEOUT
    global FIRST_BATCH_SIZE, NEXT_BATCH_SIZE

    # Read the chosen index from Kodi settings
    try:
        robot_idx = _addon.getSettingInt('robot_selectat')
    except Exception:
        robot_idx = 0

    try:
        # Read the thinking level setting from Kodi
        thinking_idx = _addon.getSettingInt('gemini_thinking_level')
        thinking_levels = ["minimal", "low", "medium", "high", "xhigh"]
        selected_thinking_level = thinking_levels[thinking_idx] if 0 <= thinking_idx < len(thinking_levels) else "medium"
    except Exception:
        selected_thinking_level = "medium"

    try:
        temperature = _addon.getSettingInt('gemini_temperature') * 0.1
    except:
        temperature = 1.0

    if robot_idx == 8:
        # --- OPTION: OpenRouter (OpenAI-compatible API, many models) ---
        _ACTIVE_PROVIDER = "openrouter"
        try:
            or_choice = _addon.getSettingInt('openrouter_model_choice')
        except Exception:
            or_choice = 0
        try:
            or_custom = _addon.getSetting('openrouter_model_custom').strip()
        except Exception:
            or_custom = ''
        or_map = {
            0: ["openai/gpt-6-luna", "google/gemini-3.1-flash-lite"],
            1: ["openai/gpt-6-luna"],
            2: ["openai/gpt-6.1-terra"],
            3: ["google/gemini-3.1-flash-lite"],
            4: ["google/gemini-3.6-flash"],
        }
        if or_choice == 5 and or_custom:
            openrouter_models = [or_custom]
        else:
            openrouter_models = list(or_map.get(or_choice, or_map[0]))
        MODEL_PREFERAT = openrouter_models
        FIRST_BATCH_MODEL = openrouter_models[0]
        FIRST_BATCH_TIMEOUT = 300
        FIRST_BATCH_SIZE = 20
        NEXT_BATCH_SIZE = 50
        temperature = 0.2
        _log_info(f"OpenRouter mode activated: models={openrouter_models}, First batch={FIRST_BATCH_SIZE}, Next={NEXT_BATCH_SIZE}.")

    elif robot_idx == 9:
        # --- OPTION: SubMaker (ElfHosted API, user's session token) ---
        _ACTIVE_PROVIDER = "submaker"
        MODEL_PREFERAT = ["submaker"]
        FIRST_BATCH_MODEL = "submaker"
        FIRST_BATCH_TIMEOUT = SUBMAKER_TIMEOUT
        FIRST_BATCH_SIZE = 100
        NEXT_BATCH_SIZE = 300
        _log_info(f"SubMaker mode activated: First batch={FIRST_BATCH_SIZE}, Next={NEXT_BATCH_SIZE}, timeout={SUBMAKER_TIMEOUT}s.")

    elif robot_idx == 10:
        # --- OPTION: Groq (OpenAI-compatible API, GPT-OSS 120B only - like Nuvio) ---
        _ACTIVE_PROVIDER = "groq"
        MODEL_PREFERAT = [GROQ_DEFAULT_MODEL]
        FIRST_BATCH_MODEL = GROQ_DEFAULT_MODEL
        FIRST_BATCH_TIMEOUT = 300
        FIRST_BATCH_SIZE = 100
        NEXT_BATCH_SIZE = 100   # free Groq TPM is 8K: ~100 lines per request fits, 150 can exceed it
        _log_info(f"Groq mode activated: model={GROQ_DEFAULT_MODEL}, First batch={FIRST_BATCH_SIZE}, Next={NEXT_BATCH_SIZE}.")

    elif robot_idx == 11:
        # --- OPTION: OpenAI direct (ChatGPT: GPT-6 Luna / Terra) ---
        _ACTIVE_PROVIDER = "openai"
        try:
            oa_choice = _addon.getSettingInt('openai_model_choice')
        except Exception:
            oa_choice = 0
        oa_map = {
            0: ["gpt-6-luna"],
            1: ["gpt-6.1-terra", "gpt-6-luna"],
        }
        oa_models = list(oa_map.get(oa_choice, oa_map[0]))
        MODEL_PREFERAT = oa_models
        FIRST_BATCH_MODEL = oa_models[0]
        FIRST_BATCH_TIMEOUT = 300
        FIRST_BATCH_SIZE = 20
        NEXT_BATCH_SIZE = 50
        _log_info(f"OpenAI mode activated: models={oa_models}, First batch={FIRST_BATCH_SIZE}, Next={NEXT_BATCH_SIZE}.")

    elif robot_idx == 12:
        # --- OPTION: Claude direct (Anthropic: Sonnet 5.5 / Haiku 5.5) ---
        _ACTIVE_PROVIDER = "claude"
        try:
            cl_choice = _addon.getSettingInt('claude_model_choice')
        except Exception:
            cl_choice = 0
        cl_map = {
            0: ["claude-sonnet-5-5", "claude-haiku-5-5"],
            1: ["claude-sonnet-5-5"],
            2: ["claude-haiku-5-5"],
        }
        cl_models = list(cl_map.get(cl_choice, cl_map[0]))
        MODEL_PREFERAT = cl_models
        FIRST_BATCH_MODEL = cl_models[0]
        FIRST_BATCH_TIMEOUT = 300
        FIRST_BATCH_SIZE = 20
        NEXT_BATCH_SIZE = 50
        _log_info(f"Claude mode activated: models={cl_models}, First batch={FIRST_BATCH_SIZE}, Next={NEXT_BATCH_SIZE}.")

    elif robot_idx == 3:
        # --- OPTION: Gemini Slow (Flash 3 Preview) ---
        MODEL_PREFERAT = ["gemini-3-flash-preview"]
        FIRST_BATCH_MODEL = "gemini-3-flash-preview"
        FIRST_BATCH_TIMEOUT = 300
        FIRST_BATCH_SIZE = 200
        
        try:
            slow_idx = _addon.getSettingInt('gemini_slow_batch')
            if slow_idx == 0: NEXT_BATCH_SIZE = 300
            elif slow_idx == 1: NEXT_BATCH_SIZE = 400
            elif slow_idx == 2: NEXT_BATCH_SIZE = 500
            else: NEXT_BATCH_SIZE = 300
        except Exception:
            NEXT_BATCH_SIZE = 300
            
        _log_info(f"SLOW mode (Flash 3 Preview) activated: First batch={FIRST_BATCH_SIZE}, Next={NEXT_BATCH_SIZE}, Temperature={temperature}.")

    elif robot_idx == 4:
        # --- OPTION: Gemini Slow (Flash 3.5) ---
        MODEL_PREFERAT = ["gemini-3.5-flash"]
        FIRST_BATCH_MODEL = "gemini-3.5-flash"
        FIRST_BATCH_TIMEOUT = 300
        FIRST_BATCH_SIZE = 200
        
        try:
            slow_idx = _addon.getSettingInt('gemini_slow_batch')
            if slow_idx == 0: NEXT_BATCH_SIZE = 300
            elif slow_idx == 1: NEXT_BATCH_SIZE = 400
            elif slow_idx == 2: NEXT_BATCH_SIZE = 500
            else: NEXT_BATCH_SIZE = 300
        except Exception:
            NEXT_BATCH_SIZE = 300
            
        _log_info(f"SLOW mode (Flash 3.5) activated: First batch={FIRST_BATCH_SIZE}, Next={NEXT_BATCH_SIZE}, Temperature={temperature}.")

    elif robot_idx == 5:
        # --- OPTION: Gemini Slow (Flash 3.6) ---
        MODEL_PREFERAT = ["gemini-3.6-flash"]
        FIRST_BATCH_MODEL = "gemini-3.6-flash"
        FIRST_BATCH_TIMEOUT = 300
        FIRST_BATCH_SIZE = 200
        
        try:
            slow_idx = _addon.getSettingInt('gemini_slow_batch')
            if slow_idx == 0: NEXT_BATCH_SIZE = 300
            elif slow_idx == 1: NEXT_BATCH_SIZE = 400
            elif slow_idx == 2: NEXT_BATCH_SIZE = 500
            else: NEXT_BATCH_SIZE = 300
        except Exception:
            NEXT_BATCH_SIZE = 300
            
        _log_info(f"SLOW mode (Flash 3.6) activated: First batch={FIRST_BATCH_SIZE}, Next={NEXT_BATCH_SIZE}, Temperature={temperature}.")

    elif robot_idx == 7:
        # --- OPTION: Gemini Slow (Helium) ---
        MODEL_PREFERAT = ["gemini-helium"]
        FIRST_BATCH_MODEL = "gemini-helium"
        FIRST_BATCH_TIMEOUT = 300
        FIRST_BATCH_SIZE = 200

        try:
            slow_idx = _addon.getSettingInt('gemini_slow_batch')
            if slow_idx == 0: NEXT_BATCH_SIZE = 300
            elif slow_idx == 1: NEXT_BATCH_SIZE = 400
            elif slow_idx == 2: NEXT_BATCH_SIZE = 500
            else: NEXT_BATCH_SIZE = 300
        except Exception:
            NEXT_BATCH_SIZE = 300

        _log_info(f"SLOW mode (Helium) activated: First batch={FIRST_BATCH_SIZE}, Next={NEXT_BATCH_SIZE}, Temperature={temperature}.")

    elif robot_idx == 6 or mode == "slow":
        # --- OPTION: Gemini Slow (Flash 3.7) ---
        MODEL_PREFERAT = ["gemini-3.7-flash"]
        FIRST_BATCH_MODEL = "gemini-3.7-flash"
        FIRST_BATCH_TIMEOUT = 300
        FIRST_BATCH_SIZE = 200
        
        try:
            slow_idx = _addon.getSettingInt('gemini_slow_batch')
            if slow_idx == 0: NEXT_BATCH_SIZE = 300
            elif slow_idx == 1: NEXT_BATCH_SIZE = 400
            elif slow_idx == 2: NEXT_BATCH_SIZE = 500
            else: NEXT_BATCH_SIZE = 300
        except Exception:
            NEXT_BATCH_SIZE = 300
            
        _log_info(f"SLOW mode (Flash 3.7) activated: First batch={FIRST_BATCH_SIZE}, Next={NEXT_BATCH_SIZE}, Temperature={temperature}.")

    elif robot_idx == 2:
        # --- OPTION: Gemini Fast (Lite 3.5) ---
        MODEL_PREFERAT = ["gemini-3.5-flash-lite"]
        FIRST_BATCH_MODEL = "gemini-3.5-flash-lite"
        FIRST_BATCH_TIMEOUT = 300
        FIRST_BATCH_SIZE = 100
        NEXT_BATCH_SIZE = 300
        _log_info(f"FAST mode (Lite 3.5) activated: First batch={FIRST_BATCH_SIZE}, Next={NEXT_BATCH_SIZE}, Temperature={temperature}.")

    else:
        # --- OPTION: Gemini Fast (Lite) (robot_idx == 0 or default) ---
        MODEL_PREFERAT = [
            "gemini-3.1-flash-lite",
            "gemini-2.5-flash-lite",
        ]
        FIRST_BATCH_MODEL = "gemini-2.5-flash-lite"
        FIRST_BATCH_TIMEOUT = 300
        FIRST_BATCH_SIZE = 100
        NEXT_BATCH_SIZE = 300
        _log_info("FAST mode activated: Lite models (2.5 fallback 3.1). Batches: 100 / 300.")
    # ------------------------------------------------

    _init_debug(_addon)

    if _addon.getSetting('robot_activat') != 'true':
        _log_info("Disabled from settings.")
        return

    _log_debug("═══ START TRANSLATION ═══")

    # ── Collect API keys ───────────────────────────────────────
    all_keys = []
    if robot_idx == 8:
        try:
            raw_keys = _addon.getSetting('openrouter_api_key') or ''
        except Exception:
            raw_keys = ''
        for k in re.split(r'[,;\s]+', raw_keys):
            if k.strip():
                all_keys.append(k.strip())
                _log_debug(f"OpenRouter key: ...{k.strip()[-4:]} ({len(k.strip())} char)")
    elif robot_idx == 9:
        try:
            raw_sm = _addon.getSetting('submaker_token') or ''
        except Exception:
            raw_sm = ''
        for tok in _extract_submaker_tokens(raw_sm):
            all_keys.append(tok)
            _log_debug(f"SubMaker token: ...{tok[-4:]} ({len(tok)} char)")
        if raw_sm and not all_keys:
            _log_warn("SubMaker setting has no 32-character session token.")
    elif robot_idx == 10:
        try:
            raw_groq = _addon.getSetting('groq_api_key') or ''
        except Exception:
            raw_groq = ''
        for k in re.split(r'[,;\s]+', raw_groq):
            if k.strip():
                all_keys.append(k.strip())
                _log_debug(f"Groq key: ...{k.strip()[-4:]} ({len(k.strip())} char)")
    elif robot_idx == 11:
        try:
            raw_oa = _addon.getSetting('openai_api_key') or ''
        except Exception:
            raw_oa = ''
        for k in re.split(r'[,;\s]+', raw_oa):
            if k.strip():
                all_keys.append(k.strip())
                _log_debug(f"OpenAI key: ...{k.strip()[-4:]} ({len(k.strip())} char)")
    elif robot_idx == 12:
        try:
            raw_cl = _addon.getSetting('claude_api_key') or ''
        except Exception:
            raw_cl = ''
        for k in re.split(r'[,;\s]+', raw_cl):
            if k.strip():
                all_keys.append(k.strip())
                _log_debug(f"Claude key: ...{k.strip()[-4:]} ({len(k.strip())} char)")
    else:
        for i in range(1, 6):
            k = _addon.getSetting(f'api_key_{i}')
            if k and k.strip():
                all_keys.append(k.strip())
                _log_debug(f"Key {i}: ...{k.strip()[-4:]} ({len(k.strip())} char)")

    all_keys = list(dict.fromkeys(all_keys))

    # 1. MISSING KEYS PROTECTION: If there are absolutely no keys entered
    if not all_keys:
        if robot_idx == 8:
            xbmcgui.Dialog().ok(
                "SubStudio - Error",
                "No OpenRouter API key configured!\n\n"
                "1. Go to openrouter.ai/keys\n"
                "2. Create an API key\n"
                "3. Add it in Settings → OpenRouter API Key"
            )
        elif robot_idx == 9:
            xbmcgui.Dialog().ok(
                "SubStudio - Error",
                "No SubMaker token configured!\n\n"
                "1. Open submaker.elfhosted.com\n"
                "2. Add your Gemini API key and save\n"
                "3. Copy the Install URL (.../addon/TOKEN/manifest.json)\n"
                "4. Paste the URL in Settings → SubMaker Token or Install URL"
            )
        elif robot_idx == 10:
            xbmcgui.Dialog().ok(
                "SubStudio - Error",
                "No Groq API key configured!\n\n"
                "1. Go to console.groq.com/keys\n"
                "2. Create an API key\n"
                "3. Add it in Settings → Groq API Key"
            )
        elif robot_idx == 11:
            xbmcgui.Dialog().ok(
                "SubStudio - Error",
                "No OpenAI API key configured!\n\n"
                "1. Go to platform.openai.com/api-keys\n"
                "2. Create an API key\n"
                "3. Add it in Settings → OpenAI API Key"
            )
        elif robot_idx == 12:
            xbmcgui.Dialog().ok(
                "SubStudio - Error",
                "No Claude (Anthropic) API key configured!\n\n"
                "1. Go to console.anthropic.com/settings/keys\n"
                "2. Create an API key\n"
                "3. Add it in Settings → Claude API Key"
            )
        else:
            xbmcgui.Dialog().ok(
                "SubStudio - Error",
                "No API key configured!\n\n"
                "1. Go to aistudio.google.com\n"
                "2. Create a free API key\n"
                "3. Add it in Settings → Gemini API Key"
            )
        return

    # --- ONLINE KEY VALIDATION ---
    def _validate_gemini_key(key):
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models?key={key}"
            req = urllib.request.Request(url)
            with urllib.request.urlopen(req, timeout=5): return True
        except urllib.error.HTTPError as e:
            if e.code == 400: return False # 400 = API Key Invalid
        except Exception: return True # Network error, let it pass
        return True

    def _validate_openrouter_key(key):
        try:
            req = urllib.request.Request(
                "https://openrouter.ai/api/v1/key",
                headers={"Authorization": f"Bearer {key}"},
            )
            with urllib.request.urlopen(req, timeout=6): return True
        except urllib.error.HTTPError as e:
            if e.code in (401, 403): return False
        except Exception: return True # Network error, let it pass
        return True

    def _openrouter_credits(key):
        try:
            req = urllib.request.Request(
                "https://openrouter.ai/api/v1/credits",
                headers={"Authorization": f"Bearer {key}"},
            )
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode('utf-8', errors='replace'))
            d = data.get('data') if isinstance(data, dict) else None
            if isinstance(d, dict):
                total = float(d.get('total_credits') or 0.0)
                used = float(d.get('total_usage') or 0.0)
                return total, used
        except Exception:
            pass
        return None

    def _validate_groq_key(key):
        try:
            req = urllib.request.Request(
                GROQ_MODELS_URL,
                headers={"Authorization": f"Bearer {key}", "Accept": "application/json",
                         "User-Agent": "SubStudio/1.0"},
            )
            with urllib.request.urlopen(req, timeout=6): return True
        except urllib.error.HTTPError as e:
            if e.code in (401, 403): return False
        except Exception: return True
        return True

    def _validate_openai_key(key):
        try:
            req = urllib.request.Request(
                OPENAI_MODELS_URL,
                headers={"Authorization": f"Bearer {key}", "Accept": "application/json",
                         "User-Agent": "SubStudio/1.0"},
            )
            with urllib.request.urlopen(req, timeout=6): return True
        except urllib.error.HTTPError as e:
            if e.code in (401, 403): return False
        except Exception: return True
        return True

    def _validate_claude_key(key):
        try:
            req = urllib.request.Request(
                CLAUDE_MODELS_URL,
                headers={"x-api-key": key, "anthropic-version": CLAUDE_API_VERSION,
                         "Accept": "application/json", "User-Agent": "SubStudio/1.0"},
            )
            with urllib.request.urlopen(req, timeout=6): return True
        except urllib.error.HTTPError as e:
            if e.code in (401, 403): return False
        except Exception: return True
        return True

    def _validate_submaker_token(token):
        try:
            req = urllib.request.Request(
                f"{SUBMAKER_SESSION_URL}{token}",
                headers={"Accept": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=8): return True
        except urllib.error.HTTPError as e:
            if e.code in (400, 401, 404): return False
        except Exception: return True # Network error, let it pass
        return True

    if robot_idx == 8:
        valid_keys = [k for k in all_keys if _validate_openrouter_key(k)]
    elif robot_idx == 9:
        valid_keys = [k for k in all_keys if _validate_submaker_token(k)]
    elif robot_idx == 10:
        valid_keys = [k for k in all_keys if _validate_groq_key(k)]
    elif robot_idx == 11:
        valid_keys = [k for k in all_keys if _validate_openai_key(k)]
    elif robot_idx == 12:
        valid_keys = [k for k in all_keys if _validate_claude_key(k)]
    else:
        valid_keys = [k for k in all_keys if _validate_gemini_key(k)]

    # 2. INVALID KEYS PROTECTION: Keys were entered, but they are wrong/expired
    if not valid_keys:
        if robot_idx == 8:
            xbmcgui.Dialog().notification("OpenRouter Robot", "The entered API key is INVALID!", xbmcgui.NOTIFICATION_ERROR, 5000)
        elif robot_idx == 9:
            xbmcgui.Dialog().notification("SubMaker Robot", "The entered SubMaker token is INVALID or expired!", xbmcgui.NOTIFICATION_ERROR, 5000)
        elif robot_idx == 10:
            xbmcgui.Dialog().notification("Groq Robot", "The entered API key is INVALID!", xbmcgui.NOTIFICATION_ERROR, 5000)
        elif robot_idx == 11:
            xbmcgui.Dialog().notification("OpenAI Robot", "The entered API key is INVALID!", xbmcgui.NOTIFICATION_ERROR, 5000)
        elif robot_idx == 12:
            xbmcgui.Dialog().notification("Claude Robot", "The entered API key is INVALID!", xbmcgui.NOTIFICATION_ERROR, 5000)
        else:
            xbmcgui.Dialog().notification("Gemini Robot", "The entered API keys are INVALID!", xbmcgui.NOTIFICATION_ERROR, 5000)
        return

    all_keys = valid_keys
    # ---------------------------------------------

    if _ACTIVE_PROVIDER == 'gemini' and robot_idx in (3, 4, 5, 6, 7):
        try:
            _quota_profile = xbmcvfs.translatePath(
                f'special://profile/addon_data/{sub_addon_id}/')
        except Exception:
            _quota_profile = ''
        _init_gemini_quota_state(
            MODEL_PREFERAT[0] if MODEL_PREFERAT else FIRST_BATCH_MODEL,
            GEMINI_SLOW_FALLBACK_MODELS, all_keys, _quota_profile)

    masked = [f"...{k[-4:]}" for k in all_keys]
    _log_info(f"{len(all_keys)} API keys: {masked}")

    if robot_idx == 8:
        for k in all_keys:
            credits = _openrouter_credits(k)
            if credits is not None:
                total, used = credits
                left = total - used
                _log_info(f"OpenRouter credits ...{k[-4:]}: total=${total:.2f}, used=${used:.2f}, left=${left:.2f}")
                if left <= 0:
                    _log_warn(f"OpenRouter account has NO credits (${left:.2f}); paid models will fail with HTTP 402. "
                              f"Add credits at https://openrouter.ai/settings/credits or pick a free model "
                              f"(Custom model ID: openrouter/free).")
                elif left < 0.25:
                    _log_warn(f"OpenRouter credit is very low (${left:.2f}); large batches can fail with HTTP 402 "
                              f"(in-flight budget). Top up or choose a cheaper/free model.")

    # ── Target Language ──────────────────────────────────────────────
    langs = ["ro", "en", "es", "fr", "de", "it", "hu", "pt", "ru", "tr",
             "bg", "el", "pl", "cs", "nl", "id", "ar"]
    try:
        lang_idx = _addon.getSettingInt('subs_languages')
        target_lang = langs[lang_idx]
        _log_debug(f"Language: index={lang_idx}, code={target_lang}")
    except Exception:
        target_lang = "ro"

    # ── Auto-pause setting ────────────────────────────────────────
    # AUTO_PAUSE REMOVED — main cause for Android crash.
    # setSubtitles called while player was paused/resumed → Libass race condition.

    # ── Find source SRT file ───────────────────────────────
    profile_path = xbmcvfs.translatePath(
        f'special://profile/addon_data/{sub_addon_id}/')
    _log_debug(f"Profile path: {profile_path}")

    try:
        res = xbmcvfs.listdir(profile_path)
        files = res[1] if isinstance(res, tuple) else res
        _log_debug(f"Files: {files}")
    except Exception as e:
        _log_error(f"listdir failed: {e}")
        return

    lang_pattern = re.compile(
        r'\.(' + '|'.join(langs) + r')\.srt$', re.IGNORECASE)

    srt_files = [
        f for f in files
        if f.lower().endswith('.srt')
        and not lang_pattern.search(f)
    ]

    if not srt_files:
        srt_files = [f for f in files if f.lower().endswith('.srt')]

    if not srt_files:
        _log_warn("No SRT file found.")
        _notify('No SRT file to translate!')
        return

    original_name = srt_files[0]
    sub_path = os.path.join(profile_path, original_name)
    _log_info(f"Translating {original_name} → {target_lang}")

    # ── Read content ──────────────────────────────────────────
    try:
        fh = xbmcvfs.File(sub_path)
        content = fh.read()
        fh.close()
        _log_debug(f"File read: {len(content) if content else 0} bytes")
    except Exception as e:
        _log_error(f"Cannot read file: {e}")
        return

    if not content:
        _log_error("Empty SRT file.")
        return

    # ── SRT Parsing ──────────────────────────────────────────────
    blocks = parse_srt(content)
    if not blocks and not progressive:
        _log_error("0 valid SRT blocks.")
        _notify('Invalid SRT file (0 blocks)!')
        return

    total_lines = len(blocks)
    _log_debug(f"First: ID={blocks[0][0]}, text={blocks[0][2][:50]}")
    _log_debug(f"Last: ID={blocks[-1][0]}, text={blocks[-1][2][:50]}")

    # ── Create batches ─────────────────────────────────────────
    batches = _make_batches(blocks)
    total_batches = len(batches)
    batch_info = ", ".join([str(len(b)) for b in batches])
    _log_info(f"{total_lines} lines → {total_batches} batches [{batch_info}]")

    # ── Output file ────────────────────────────────────────────
    if robot_idx == 1:
        suffix = "(3.1-lite)"
    elif robot_idx == 2:
        suffix = "(3.5-lite)"
    elif robot_idx == 3:
        suffix = "(3.0)"
    elif robot_idx == 4:
        suffix = "(3.5)"
    elif robot_idx == 5:
        suffix = "(3.6)"
    elif robot_idx == 6:
        suffix = "(3.7)"
    elif robot_idx == 7:
        suffix = "(helium)"
    elif robot_idx == 8:
        suffix = "(OpenRouter)"
    elif robot_idx == 9:
        suffix = "(SubMaker)"
    elif robot_idx == 10:
        suffix = "(Groq)"
    elif robot_idx == 11:
        suffix = "(OpenAI)"
    elif robot_idx == 12:
        suffix = "(Claude)"
    else:
        suffix = ""
    output_name = _make_output_name(original_name, target_lang, suffix)
    output_path = os.path.join(profile_path, output_name)
    _log_info(f"Output → {output_name}")

    if xbmcvfs.exists(output_path):
        xbmcvfs.delete(output_path)

    try:
        temp_root = xbmcvfs.translatePath('special://temp/substudio_subs/')
        active_sub_path = os.path.join(
            temp_root, f"gemini_active_{int(time.time())}", output_name
        )
    except Exception:
        active_sub_path = None

    if progressive:
        _run_progressive_gemini(sub_addon_id, target_lang, original_name, sub_path,
                                output_path, output_name, active_sub_path, all_keys,
                                selected_thinking_level, temperature, robot_idx, blocks,
                                result_info=result_info)
        return

    if robot_idx in (8, 11, 12):
        provider = 'openrouter' if robot_idx == 8 else ('openai' if robot_idx == 11 else 'claude')
        nuvio_complete = _run_nuvio_robot(provider, sub_addon_id, target_lang, blocks, total_lines, profile_path,
                                          output_path, output_name, active_sub_path, all_keys,
                                          selected_thinking_level, temperature, robot_idx)
        if isinstance(result_info, dict):
            result_info.update({
                'complete': bool(nuvio_complete),
                'output_path': output_path,
                'output_name': output_name,
                'active_path': active_sub_path or '',
            })
        return

    _LANG_NAME = {"ro":"Romanian","en":"English","es":"Spanish","fr":"French","de":"German","it":"Italian","hu":"Hungarian","pt":"Portuguese","ru":"Russian","tr":"Turkish","bg":"Bulgarian","el":"Greek","pl":"Polish","cs":"Czech","nl":"Dutch","id":"Indonesian","ar":"Arabic"}
    _lang_display = _LANG_NAME.get(target_lang, target_lang.upper())
    _notify(f'[B][COLOR orange]{_lang_display}[/COLOR][/B]: [B][COLOR yellow]{total_lines}[/COLOR][/B] lines, '
            f'[B][COLOR lime]{total_batches}[/COLOR][/B] batches')

    # ── Progress ─────────────────────────────────────────────────
    pDialog = xbmcgui.DialogProgressBG()
    pDialog.create(ADDON_NAME,
                   f'Translating → [B][COLOR orange]{_lang_display} [COLOR lime](0/{total_batches})[/COLOR][/B]')

    # ══════════════════════════════════════════════════════════════
    #  SEQUENTIAL LOOP (protected with try/finally)
    # ══════════════════════════════════════════════════════════════
    completed = 0
    failed = 0
    first_done = False
    start_time = time.time()
    all_chunks = []
    player_stopped = False
    quota_exhausted = False

    try:
        for batch_idx, batch in enumerate(batches):
            if not _player_has_media():
                _log_info("Player stopped completely, stopping translation.")
                player_stopped = True
                break

            batch_size = len(batch)
            batch_start = time.time()
            
            # --- EXACT LINE DISPLAY IN LOG ---
            if batch_size > 0:
                first_line_id = batch[0][0]
                last_line_id = batch[-1][0]
                _log_info(f"Batch {batch_idx+1}/{total_batches} ({batch_size} lines: {first_line_id} - {last_line_id})...")
            else:
                _log_info(f"Batch {batch_idx+1}/{total_batches} (0 lines)...")

            chunk = None
            model_used = ""

            for attempt in range(MAX_RETRIES):
                if not _player_has_media():
                    _log_info("Player stopped during retry, stopping.")
                    player_stopped = True
                    break

                active_keys = [k for k in all_keys if not _is_blocked(k)]
                if not active_keys:
                    _log_error(f"All keys blocked! {_last_block_reason}".strip())
                    _notify(f'All API keys are blocked! {_last_block_reason}'.strip(), duration=5000)
                    break

                chunk, model_used = translate_one_batch(
                    batch, target_lang, active_keys, batch_index=batch_idx,
                    thinking_level=selected_thinking_level,
                    temperature=temperature)

                # 1. CRITICAL PROTECTION: Check for ABORT FIRST, before anything else
                if model_used == "ABORT" or not _player_has_media():
                    player_stopped = True
                    break

                # 2. If translation succeeded, move to next batch
                if chunk:
                    break

                # 2b. Non-retryable batch error (OpenRouter 403 moderation/restriction):
                # do not waste 10 retries, keep the key active and move to the next batch.
                if model_used == "NO_RETRY":
                    _log_warn(f"Batch {batch_idx+1} skipped without retries ({_last_block_reason or 'forbidden/moderation'}).")
                    break

                # No key has any quota left on the slow OR the lite models today:
                # retrying this or the remaining batches would fail the same way.
                if (_ACTIVE_PROVIDER == 'gemini' and _gemini_slow_fallback_enabled
                        and _gemini_quota_fully_exhausted(all_keys)):
                    _log_error("All Gemini keys and fallback models are quota-exhausted today; stopping translation.")
                    quota_exhausted = True
                    break

                wait = PAUZA_DUPA_EROARE * (attempt + 1)
                if _ACTIVE_PROVIDER in ('openrouter', 'groq') and _last_retry_after > 0:
                    wait = max(wait, min(120.0, _last_retry_after))
                    _last_retry_after = 0.0
                _log_warn(f"Batch {batch_idx+1} failed, retry {attempt+1}/{MAX_RETRIES} "
                          f"(waiting {int(wait)}s)")
                pDialog.update(
                    int(batch_idx / total_batches * 100),
                    ADDON_NAME,
                    f'Retry {attempt+1} batch {batch_idx+1}...')

                for w in range(int(wait)):
                    if not _player_has_media():
                        player_stopped = True
                        break
                    time.sleep(1)
                if player_stopped:
                    break

            if player_stopped or quota_exhausted:
                break

            batch_elapsed = int(time.time() - batch_start)
            b_min = batch_elapsed // 60
            b_sec = batch_elapsed % 60

            if chunk:
                all_chunks.append(chunk)
                completed += 1

                # NEW: Activate subtitle on screen EVERY time a batch is translated
                # This way, Kodi reloads the updated SRT file and text no longer disappears at minute 6.
                ok = _write_and_activate(
                    output_path, all_chunks, target_lang,
                    activate=True, activate_path=active_sub_path
                )
                
                _log_info(f"Batch {batch_idx+1}/{total_batches} translated successfully in {b_min}m {b_sec}s.")

                if not first_done and ok:
                    first_done = True
                    elapsed = int(time.time() - start_time)
                    _notify(f'First [B][COLOR yellow]{batch_size}[/COLOR][/B] lines translated [B][COLOR lime]({elapsed}s)[/COLOR][/B]!')
            else:
                # INVISIBLE FALLBACK: If Gemini absolutely fails after all 10 tries,
                # we build the SRT segment, but with EMPTY text. Thus, Kodi will skip these lines 
                # and the screen will remain clean, without showing English.
                failed += 1
                fallback = ""
                for b_id, timing, text in batch:
                    # Intentionally leave the text empty. (Kodi will ignore the block during playback).
                    fallback += f"{b_id}\n{timing}\n \n\n"
                    
                all_chunks.append(fallback)
                is_last_batch = (batch_idx == total_batches - 1)
                _write_and_activate(
                    output_path, all_chunks, target_lang,
                    activate=not first_done or is_last_batch,
                    activate_path=active_sub_path
                )
                _log_warn(f"Batch {batch_idx+1} PERMANENTLY FAILED after {MAX_RETRIES} tries. {batch_size} empty lines were written.")

            pct = int((batch_idx + 1) / total_batches * 100)
            active = len(all_keys) - len(_blocked_keys)
            elapsed = int(time.time() - start_time)

            if batch_idx + 1 < total_batches:
                avg = elapsed / (batch_idx + 1)
                remaining = int(avg * (total_batches - batch_idx - 1))
                time_str = f"~{remaining}s remaining"
            else:
                time_str = "finishing..."

            pDialog.update(pct, ADDON_NAME,
                           f'{batch_idx+1}/{total_batches} | '
                           f'Keys: {active}/{len(all_keys)} | {time_str}')

            if batch_idx < total_batches - 1:
                _log_debug(f"Pause {PAUZA_INTRE_BATCH}s...")
                for sec in range(PAUZA_INTRE_BATCH):
                    if not _player_has_media():
                        _log_info("Player stopped during pause.")
                        player_stopped = True
                        break
                    time.sleep(1)
                if player_stopped:
                    break

    except Exception as e:
        _log_error(f"CRITICAL ERROR in translation loop: {type(e).__name__}: {e}")
        _notify('Critical translation error!', duration=5000)

    finally:
        # ── ALWAYS CLOSE PROGRESS ─────────────────────────
        try:
            pDialog.close()
        except Exception:
            pass
        xbmc.sleep(300)
        try:
            pDialog.close()
        except Exception:
            pass

    # ── Check completion ──────────────────────────────────────
    all_processed = (completed + failed) >= total_batches
    fully_complete = all_processed and failed == 0

    total_time = int(time.time() - start_time)
    minutes = total_time // 60
    seconds = total_time % 60

    if completed > 0:
        # Re-write and activate the final file (original timings kept)
        _write_and_activate(
            output_path, all_chunks, target_lang,
            activate=True, is_final=True, activate_path=active_sub_path
        )

        msg = f'[B][COLOR lime]Complete![/COLOR][/B] [B]{completed}/{total_batches}[/B] in [B][COLOR pink]{minutes}m{seconds}s[/COLOR][/B]'
        if failed > 0:
            msg += f' ({failed} errors)'
        if player_stopped:
            msg += ' (stopped)'
        if quota_exhausted:
            msg += ' (quota exhausted)'

        if fully_complete:
            _save_translation(output_path, output_name, sub_addon_id)
            xbmc.sleep(3200)  # Let "Saved permanently" appear, then "Complete!"
        _notify(msg, duration=5000)
    else:
        if quota_exhausted:
            _notify('[B][COLOR red]Translation failed completely! (API quota exhausted)[/COLOR][/B]', duration=5000)
        else:
            _notify('[B][COLOR red]Translation failed completely![/COLOR][/B]', duration=5000)

    _log_info(f"FINISHED — {completed}/{total_batches} OK, "
              f"{failed} errors, {minutes}m{seconds}s. "
              f"Complete: {fully_complete}, quota_exhausted={quota_exhausted}")
    _log_debug("═══ END TRANSLATION ═══")
    if isinstance(result_info, dict):
        result_info.update({
            'complete': bool(fully_complete),
            'output_path': output_path,
            'output_name': output_name,
            'active_path': active_sub_path or '',
        })

# ═══════════════════════════════════════════════════════════════════
#  PROGRESSIVE (LIVE) TRANSLATION — Usenet VFS embedded subtitle
#  The source SRT grows while the film plays; new blocks are translated
#  as they appear and the same temp subtitle path is updated in place.
# ═══════════════════════════════════════════════════════════════════
PROGRESSIVE_MAX_WAIT = 45.0


def _live_timing_end_seconds(timing):
    try:
        _left, right = str(timing).split('-->', 1)
        h, m, rest = right.strip().split(':')
        s, ms = rest.split(',')
        return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0
    except Exception:
        return 0.0


def _live_player_time():
    try:
        return float(xbmc.Player().getTime() or 0.0)
    except Exception:
        return 0.0


def _live_coverage(blocks, translated):
    coverage = 0.0
    for _b_id, timing, text in blocks:
        if (timing, text) in translated:
            end = _live_timing_end_seconds(timing)
            if end > coverage:
                coverage = end
    return coverage


def _live_lang_display(code):
    names = {"ro": "Romanian", "en": "English", "es": "Spanish", "fr": "French",
             "de": "German", "it": "Italian", "hu": "Hungarian", "pt": "Portuguese",
             "ru": "Russian", "tr": "Turkish", "bg": "Bulgarian", "el": "Greek",
             "pl": "Polish", "cs": "Czech", "nl": "Dutch", "id": "Indonesian",
             "ar": "Arabic"}
    return names.get(code, code.upper())


def _read_live_source(path):
    try:
        fh = xbmcvfs.File(path)
        content = fh.read()
        fh.close()
        if isinstance(content, bytes):
            content = content.decode('utf-8-sig', errors='replace')
        return content or ''
    except Exception:
        return ''


def _live_source_marker_complete(path):
    """True only when the embedded live reader reached the END of the track.
    The worker writes 'done' when follower.done, 'stopped' when playback ended early."""
    try:
        if not (xbmcvfs.exists(path) or os.path.exists(path)):
            return False
        fh = xbmcvfs.File(path)
        raw = fh.read()
        fh.close()
        if isinstance(raw, bytes):
            raw = raw.decode('utf-8', errors='ignore')
        return (raw or '').strip().lower() == 'done'
    except Exception:
        try:
            with open(path, 'r', encoding='utf-8', errors='ignore') as fh:
                return (fh.read() or '').strip().lower() == 'done'
        except Exception:
            return False


def _srt_from_live_map(blocks, translated):
    parts = []
    for b_id, timing, text in blocks:
        value = translated.get((timing, text))
        if value is None:
            value = text
        if value:
            parts.append(f"{b_id}\r\n{timing}\r\n{value}\r\n")
    return '\r\n'.join(parts)


def _write_live_file(path, srt_content):
    try:
        raw = repair_mojibake(srt_content).encode('utf-8')
        with open(path, 'wb') as handle:
            handle.write(raw)
        return True
    except Exception as exc:
        _log_error(f"Live final write failed: {exc}")
        return False


def _run_progressive_gemini(sub_addon_id, target_lang, original_name, sub_path, output_path,
                            output_name, active_sub_path, all_keys, thinking_level,
                            temperature, robot_idx, first_blocks, result_info=None):
    translated = {}
    last_sig = None
    pending_since = None
    started = time.time()
    done_marker = sub_path + '.done'
    batch_no = 0
    completed = False
    _log_info(f"Progressive translation {original_name} -> {output_name} (live source)")
    _notify(f'[B][COLOR orange]{_live_lang_display(target_lang)}[/COLOR][/B]: '
            f'[B][COLOR lime]live[/COLOR][/B] from the video')
    pDialog = xbmcgui.DialogProgressBG()
    try:
        pDialog.create(ADDON_NAME, 'Translating live subtitle...')
    except Exception:
        pDialog = None
    try:
        while True:
            if not _player_has_media():
                _log_info("Player stopped; ending live translation.")
                break
            content = _read_live_source(sub_path)
            blocks = parse_srt(content) if content else []
            if not blocks:
                blocks = list(first_blocks or [])
            pending = []
            for b_id, timing, text in blocks:
                key = (timing, text)
                if key not in translated:
                    pending.append((key, b_id, timing, text))
            source_done = _live_source_marker_complete(done_marker)
            now = time.time()
            if pending:
                if pending_since is None:
                    pending_since = now
                waited = now - pending_since
                limit = FIRST_BATCH_SIZE if not translated else NEXT_BATCH_SIZE
                safe_ahead = 25.0 if robot_idx in (1, 2) else 50.0
                coverage = _live_coverage(blocks, translated)
                play_t = _live_player_time()
                behind = coverage <= play_t + safe_ahead
                if (not translated or source_done or behind
                        or len(pending) >= limit or waited >= PROGRESSIVE_MAX_WAIT):
                    batch = pending[:limit]
                    _log_info(f"Live batch: {len(batch)} line(s) (pending {len(pending)}, "
                              f"coverage {int(coverage)}s, player {int(play_t)}s)")
                    batch_blocks = [(b_id, timing, text) for _key, b_id, timing, text in batch]
                    active_keys = [k for k in all_keys if not _is_blocked(k)]
                    if not active_keys:
                        _log_error("All API keys are blocked!")
                        break
                    chunk, model_used = translate_one_batch(
                        batch_blocks, target_lang, active_keys, batch_index=batch_no,
                        thinking_level=thinking_level, temperature=temperature)
                    batch_no += 1
                    pending_since = None
                    if model_used == "ABORT" or not _player_has_media():
                        break
                    if chunk:
                        parsed = {}
                        for p_bid, _p_timing, p_text in parse_srt(chunk):
                            parsed[str(p_bid)] = p_text
                        for key, b_id, timing, text in batch:
                            translated[key] = parsed.get(str(b_id), '')
                    else:
                        # Never mark untranslated lines as translated: they stay pending
                        # (and the file is not saved permanently unless all blocks succeed).
                        _log_warn("Live batch failed after retries; lines left untranslated.")
                        if (_ACTIVE_PROVIDER == 'gemini' and _gemini_slow_fallback_enabled
                                and _gemini_quota_fully_exhausted(all_keys)):
                            _log_error("All Gemini keys and fallback models are quota-exhausted today; ending live translation.")
                            break
            else:
                pending_since = None
            sig = (len(blocks), len(translated))
            if blocks and sig != last_sig:
                srt_now = _srt_from_live_map(blocks, translated)
                _write_and_activate(output_path, [srt_now], target_lang, activate=True,
                                    activate_path=active_sub_path)
                last_sig = sig
            if source_done and not pending:
                completed = True
                break
            if pDialog is not None:
                try:
                    pDialog.update(0, ADDON_NAME, f'Live: {len(translated)}/{len(blocks)} lines')
                except Exception:
                    pass
            time.sleep(1.0)
    except Exception as exc:
        _log_error(f"Live critical error: {type(exc).__name__}: {exc}")
    finally:
        try:
            pDialog.close()
        except Exception:
            pass

    content = _read_live_source(sub_path)
    blocks = parse_srt(content) if content else []
    if not blocks:
        blocks = list(first_blocks or [])
    leftover = [item for item in blocks if (item[1], item[2]) not in translated]
    if leftover:
        try:
            active_keys = [k for k in all_keys if not _is_blocked(k)]
            for start in range(0, len(leftover), NEXT_BATCH_SIZE):
                chunk = leftover[start:start + NEXT_BATCH_SIZE]
                if not active_keys:
                    break
                if (_ACTIVE_PROVIDER == 'gemini' and _gemini_slow_fallback_enabled
                        and _gemini_quota_fully_exhausted(all_keys)):
                    _log_warn("Skipping live leftover: all Gemini keys and fallback models are quota-exhausted today.")
                    break
                result_chunk, _model = translate_one_batch(
                    chunk, target_lang, active_keys, batch_index=batch_no,
                    thinking_level=thinking_level, temperature=temperature)
                batch_no += 1
                if not result_chunk:
                    break
                parsed = {}
                for p_bid, _p_timing, p_text in parse_srt(result_chunk):
                    parsed[str(p_bid)] = p_text
                for b_id, timing, text in chunk:
                    translated[(timing, text)] = parsed.get(str(b_id), '')
            _log_info(f"Live leftover translated: {len(translated)}/{len(blocks)} blocks")
        except Exception as exc:
            _log_warn(f"Live leftover error: {exc}")
    elapsed = int(time.time() - started)
    source_complete = _live_source_marker_complete(done_marker)
    all_translated = bool(blocks) and all(
        (item[1], item[2]) in translated for item in blocks)
    can_save = bool(all_translated and source_complete)
    if blocks and translated:
        srt_final = _srt_from_live_map(blocks, translated)
        _write_live_file(output_path, srt_final)
        if _player_has_media():
            _write_and_activate(output_path, [srt_final], target_lang, activate=True,
                                is_final=True, activate_path=active_sub_path)
        if can_save:
            try:
                _save_translation(output_path, output_name, sub_addon_id)
            except Exception as exc:
                _log_warn(f"Save translation error: {exc}")
            _log_info(f"LIVE FINISHED — {len(translated)}/{len(blocks)} blocks in {elapsed}s")
            _notify(f'[B][COLOR lime]{_engine_label()}[/COLOR][/B]: '
                    f'[B][COLOR yellow]{len(translated)}[/COLOR][/B] lines translated', duration=5000)
        else:
            _log_info(f"LIVE STOPPED — {len(translated)}/{len(blocks)} blocks in {elapsed}s "
                      f"(not saved: source_complete={source_complete}, all_translated={all_translated})")
            _notify(f'[B][COLOR orange]{_engine_label()} stopped[/COLOR][/B]: '
                    f'[B][COLOR yellow]{len(translated)}[/COLOR][/B]/[B]{len(blocks)}[/B] lines (not saved)',
                    duration=5000)
    else:
        _notify('[B][COLOR red]Translation failed completely![/COLOR][/B]', duration=5000)
    if isinstance(result_info, dict):
        result_info.update({
            'complete': can_save,
            'output_path': output_path,
            'output_name': output_name,
            'active_path': active_sub_path or '',
        })
