import tkinter as tk
from tkinter import scrolledtext, filedialog, messagebox, Menu, ttk
import threading
import queue
import json
import re
import os
import sys
import traceback
import hashlib
import subprocess
import webbrowser
from curl_cffi import requests as cffi_requests
import pandas as pd
from typing import Dict, Any, List, Tuple, Optional
from collections import defaultdict, Counter

APP_VERSION = "0.2.0"

DEFAULT_API_BASE = "https://sportsbook-nash.draftkings.com/api/sportscontent/dkusoh/v1"
DEFAULT_LEAGUE_ID = "88808"  # NFL

# The update source is deliberately hardcoded and not configurable: anything that
# can redirect this URL can redirect what code the app downloads and runs.
UPDATE_REPO = "yzRobo/draftkings_api_explorer"
UPDATE_API_URL = f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest"
RELEASES_PAGE_URL = f"https://github.com/{UPDATE_REPO}/releases/latest"

# --- HELPER FUNCTION FOR PYINSTALLER ---
def resource_path(relative_path):
    """ Get absolute path to resource, works for dev and for PyInstaller """
    try:
        # PyInstaller creates a temp folder and stores path in _MEIPASS
        base_path = sys._MEIPASS
    except Exception:
        base_path = os.path.abspath(".")

    return os.path.join(base_path, relative_path)

def app_data_dir() -> str:
    """
    Writable directory for output files. _MEIPASS is a temp folder that is deleted
    on exit, so bundled builds write next to the .exe instead.
    """
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))

# --- CONFIGURATION ---
def load_config() -> Dict[str, str]:
    """
    Load config.json if it is present, falling back to built-in defaults.
    Keeping the API base in config means a DraftKings host change can be worked
    around without editing code.
    """
    config = {
        'api_base': DEFAULT_API_BASE,
        'default_league_id': DEFAULT_LEAGUE_ID,
        'check_updates_on_startup': True,
    }
    try:
        with open(resource_path('config.json'), 'r', encoding='utf-8') as f:
            loaded = json.load(f)
        for key, default in config.items():
            value = loaded.get(key)
            if isinstance(default, bool):
                if isinstance(value, bool):
                    config[key] = value
            elif isinstance(value, str) and value.strip():
                config[key] = value.strip()
    except Exception:
        # A missing or malformed config is not fatal; the defaults are correct.
        pass
    return config

CONFIG = load_config()
DK_API_BASE = CONFIG['api_base']

# --- AUTO-UPDATER ---
class UpdateError(Exception):
    """Raised when an update cannot be completed safely."""

def parse_version(value: str) -> Tuple[int, ...]:
    """Turn 'v0.2.0' into (0, 2, 0). Trailing non-numeric parts are ignored."""
    cleaned = re.sub(r'^[vV]', '', (value or '').strip())
    numbers = []
    for part in re.split(r'[.\-+_]', cleaned):
        if part.isdigit():
            numbers.append(int(part))
        else:
            break
    return tuple(numbers) if numbers else (0,)

def is_newer_version(candidate: str, current: str) -> bool:
    """
    True when `candidate` is a strictly newer version than `current`.
    Compares numerically so 0.10.0 correctly beats 0.9.0.
    """
    new, old = parse_version(candidate), parse_version(current)
    width = max(len(new), len(old))
    new += (0,) * (width - len(new))
    old += (0,) * (width - len(old))
    return new > old

def fetch_latest_release() -> Dict[str, Any]:
    """Ask GitHub for the newest published release (drafts/prereleases excluded)."""
    response = cffi_requests.get(
        UPDATE_API_URL,
        headers={
            'Accept': 'application/vnd.github+json',
            'User-Agent': f'dk-api-explorer/{APP_VERSION}',
        },
        impersonate="chrome110",
        timeout=20,
    )
    response.raise_for_status()
    return response.json()

def select_exe_asset(release: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Pick the Windows executable from a release. Matched by name rather than
    position so that adding other assets later cannot break the updater.
    """
    for asset in release.get('assets', []):
        name = (asset.get('name') or '').lower()
        if name.startswith('dk_api_explorer') and name.endswith('.exe'):
            return asset
    return None

def download_verified_asset(asset: Dict[str, Any], progress=None) -> str:
    """
    Download a release asset and verify it before it is allowed anywhere near
    execution. The download lands in the target directory so the final swap is a
    same-volume rename. Returns the path to the verified file.
    """
    expected_digest = (asset.get('digest') or '')
    if not expected_digest.startswith('sha256:'):
        raise UpdateError(
            "The release asset has no SHA-256 digest published, so it cannot be "
            "verified. Update manually from the releases page instead."
        )
    expected_hash = expected_digest.split(':', 1)[1].strip().lower()
    expected_size = asset.get('size')

    url = asset.get('browser_download_url')
    if not url:
        raise UpdateError("The release asset has no download URL.")

    destination = os.path.join(app_data_dir(), f"{asset.get('name')}.download")
    if progress:
        progress(f"Downloading {asset.get('name')} ({(expected_size or 0) / 1048576:.1f} MB)...")

    response = cffi_requests.get(url, impersonate="chrome110", timeout=300)
    response.raise_for_status()
    payload = response.content

    if expected_size is not None and len(payload) != expected_size:
        raise UpdateError(
            f"Download size mismatch (expected {expected_size} bytes, got {len(payload)})."
        )

    actual_hash = hashlib.sha256(payload).hexdigest()
    if actual_hash != expected_hash:
        raise UpdateError(
            "Checksum mismatch — the download does not match the published "
            "release and has been discarded."
        )

    with open(destination, 'wb') as f:
        f.write(payload)

    if progress:
        progress("Download verified (SHA-256 matches the published release).")
    return destination

def cleanup_previous_update() -> None:
    """
    Remove the renamed executable left behind by a previous update. Windows will
    not delete a running .exe, so the old one can only be cleared on next launch.
    """
    if not getattr(sys, 'frozen', False):
        return
    stale = sys.executable + '.old'
    try:
        if os.path.exists(stale):
            os.remove(stale)
    except OSError:
        # Still locked, or no permission. It is harmless; try again next launch.
        pass

def apply_update_and_restart(downloaded_path: str) -> None:
    """
    Swap the verified download in for the running executable and relaunch.

    Windows refuses to overwrite a running .exe but does allow renaming it, so
    the current one is moved aside and deleted on the next start.
    """
    if not getattr(sys, 'frozen', False):
        raise UpdateError("Automatic replacement only applies to the packaged .exe build.")

    target = sys.executable
    backup = target + '.old'

    try:
        if os.path.exists(backup):
            os.remove(backup)
    except OSError:
        pass

    os.rename(target, backup)
    try:
        os.replace(downloaded_path, target)
    except Exception:
        # Put the working executable back before giving up.
        os.rename(backup, target)
        raise

    subprocess.Popen([target], close_fds=True)

# --- REFERENCE DATA LOADER ---
def load_and_format_reference_data() -> List[Dict]:
    """Loads reference data from the bundled JSON file."""
    try:
        # Use resource_path to find the file in dev or in the bundled .exe
        path = resource_path('id_reference.json')
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        # If there's an error, we can show it for debugging
        messagebox.showerror("Error Loading Data", f"Could not load id_reference.json.\n\nError: {e}")
        return []

# --- FEED NORMALISATION HELPERS ---
# DraftKings prefixes most futures market names with the league and season, e.g.
# "NFL 2026/27 - Matthew Stafford Regular Season Passing Yards", and on some
# markets it folds the line into the label ("Over 3949.5") instead of populating
# the separate 'points' field. Both break naive subject/line extraction, so every
# parsing path normalises through these two helpers first.
LEAGUE_SEASON_PREFIX_RE = re.compile(r'^[A-Za-z]{2,5}\s+\d{4}(?:/\d{2,4})?\s+-\s+')
# Prefixes that are never a real team or player, so must not become a 'Subject'.
GENERIC_SUBJECTS = {'regular season', 'season', 'total', 'totals', 'the'}
EMBEDDED_LINE_LABEL_RE = re.compile(r'^(Over|Under)\s+([+-]?\d+(?:\.\d+)?)$', re.IGNORECASE)

def normalize_market_name(market_name: str) -> str:
    """Strip DK's leading '<LEAGUE> <SEASON> - ' prefix from a market name."""
    return LEAGUE_SEASON_PREFIX_RE.sub('', market_name or '').strip()

def resolve_outcome(selection: Dict) -> Tuple[str, Optional[float]]:
    """
    Return a (label, points) pair for a selection, coping with both feed shapes:
    a plain 'Over' label plus a 'points' field, or a combined 'Over 3949.5' label.
    """
    label = selection.get('label', '') or ''
    points = selection.get('points')

    match = EMBEDDED_LINE_LABEL_RE.match(label.strip())
    if match:
        label = match.group(1).capitalize()
        if points is None:
            points = float(match.group(2))
        return label, points

    # Fall back to the explicit outcome type when the label is something else.
    outcome = selection.get('outcomeType')
    if outcome in ('Over', 'Under') and label not in ('Over', 'Under'):
        label = outcome

    return label, points

# --- DYNAMIC STRUCTURE ANALYZER ---
class StructureAnalyzer:
    """Analyzes API response structure to dynamically determine parsing strategy"""
    
    def __init__(self, data: Dict[str, Any], log_queue: queue.Queue):
        self.data = data
        self.log_queue = log_queue
        self.markets = data.get('markets', [])
        self.selections = data.get('selections', [])
        
    def analyze_structure(self) -> Dict[str, Any]:
        """Analyze the API response structure and return insights"""
        analysis = {
            'market_fields': self._analyze_market_fields(),
            'selection_fields': self._analyze_selection_fields(),
            'patterns': self._detect_patterns(),
            'relationships': self._analyze_relationships()
        }
        
        # Log key findings
        self.log_queue.put("\n--- API Structure Analysis ---")
        self.log_queue.put(f"Markets: {len(self.markets)} found")
        self.log_queue.put(f"Selections: {len(self.selections)} found")
        
        if self.markets:
            self.log_queue.put(f"Market fields: {', '.join(analysis['market_fields']['common_fields'])}")
        if self.selections:
            self.log_queue.put(f"Selection fields: {', '.join(analysis['selection_fields']['common_fields'])}")
        
        return analysis
    
    def _analyze_market_fields(self) -> Dict[str, Any]:
        """Analyze available fields in markets"""
        if not self.markets:
            return {'common_fields': [], 'sample_values': {}}
        
        # Get all unique fields across markets
        all_fields = set()
        field_samples = defaultdict(list)
        
        for market in self.markets[:10]:  # Sample first 10
            for field, value in market.items():
                all_fields.add(field)
                if value and len(field_samples[field]) < 3:
                    field_samples[field].append(str(value)[:50])  # Truncate long values
        
        return {
            'common_fields': sorted(list(all_fields)),
            'sample_values': dict(field_samples)
        }
    
    def _analyze_selection_fields(self) -> Dict[str, Any]:
        """Analyze available fields in selections"""
        if not self.selections:
            return {'common_fields': [], 'sample_values': {}}
        
        # Get all unique fields across selections
        all_fields = set()
        field_samples = defaultdict(list)
        
        for selection in self.selections[:20]:  # Sample first 20
            for field, value in selection.items():
                all_fields.add(field)
                if value and len(field_samples[field]) < 5:
                    field_samples[field].append(str(value)[:50])
        
        return {
            'common_fields': sorted(list(all_fields)),
            'sample_values': dict(field_samples)
        }
    
    def _detect_patterns(self) -> Dict[str, Any]:
        """Detect patterns in labels and market names"""
        patterns = {
            'label_patterns': Counter(),
            'market_name_patterns': [],
            'has_points': False,
            'has_participants': False
        }
        
        # Analyze selection labels
        for sel in self.selections:
            label = sel.get('label', '')
            if label:
                patterns['label_patterns'][label] += 1
            
            # Check for points field
            if sel.get('points') is not None:
                patterns['has_points'] = True
            
            # Check for participant fields
            for field in ['participantName', 'teamName', 'playerName', 'participant']:
                if sel.get(field):
                    patterns['has_participants'] = True
                    break
        
        # Analyze market name patterns
        for market in self.markets[:10]:
            name = market.get('name', '')
            if ' - ' in name:
                patterns['market_name_patterns'].append('dash_separator')
            if any(word in name.lower() for word in ['over', 'under', 'total']):
                patterns['market_name_patterns'].append('over_under')
            if 'regular season' in name.lower():
                patterns['market_name_patterns'].append('regular_season')
        
        return patterns
    
    def _analyze_relationships(self) -> Dict[str, Any]:
        """Analyze relationships between markets and selections"""
        relationships = {
            'market_to_selections': defaultdict(list),
            'unique_market_names': set(),
            'participant_extraction': {}
        }
        
        market_names = {m['id']: m.get('name', '') for m in self.markets}
        
        for sel in self.selections[:50]:  # Analyze first 50 selections
            market_id = sel.get('marketId')
            if market_id in market_names:
                market_name = market_names[market_id]
                relationships['unique_market_names'].add(market_name)
                
                # Try to extract participant from market name
                participant = self._extract_participant_from_market(market_name, sel)
                if participant:
                    relationships['participant_extraction'][market_name] = participant
        
        return relationships
    
    def _extract_participant_from_market(self, market_name: str, selection: Dict) -> Optional[str]:
        """Try to extract participant name from market name"""
        # First check if selection has direct participant field
        for field in ['participantName', 'teamName', 'playerName', 'participant', 'label']:
            if field in selection and selection[field] and field != 'label':
                return selection[field]
        
        # Try to extract from market name
        if ' - ' in market_name:
            return market_name.split(' - ')[0].strip()
        
        # For patterns like "Team Name Regular Season Wins"
        patterns = [
            r'^(.*?)\s+Regular Season',
            r'^(.*?)\s+Total',
            r'^(.*?)\s+to\s+',
            r'^(.*?)\s+Over',
            r'^(.*?)\s+Under'
        ]
        
        for pattern in patterns:
            match = re.match(pattern, market_name, re.IGNORECASE)
            if match:
                participant = match.group(1).strip()
                if len(participant) > 2:  # Avoid single letters
                    return participant
        
        return None

# --- ENHANCED DYNAMIC PARSER ---
class EnhancedDynamicParser:
    """Enhanced parser that uses event data for better team/player extraction"""
    
    def __init__(self, analysis: Dict[str, Any], markets_info: Dict[int, Dict], 
                 events_info: Dict[str, Dict], market_to_event: Dict[int, str]):
        self.analysis = analysis
        self.markets_info = markets_info
        self.events_info = events_info
        self.market_to_event = market_to_event
        
    def parse_selection(self, selection: Dict, market: Dict, market_type: str) -> Dict[str, Any]:
        """Parse a single selection with enhanced context"""
        result = {
            'Subject': 'N/A',
            'Proposition': 'N/A',
            'Odds': 'N/A',
            # DK flags its primary line on the selection; alternates leave it unset.
            'Main': bool(selection.get('main', False))
        }
        
        # Extract odds
        odds = selection.get('displayOdds', {}).get('american', '')
        result['Odds'] = odds.replace('−', '-') if odds else 'N/A'
        
        # Extract basic info. The league/season prefix and combined 'Over 1234.5'
        # labels are normalised away first so every branch below sees one shape.
        label, points = resolve_outcome(selection)
        market_name = normalize_market_name(market.get('name', 'Unknown Market'))
        market_id = market.get('id')

        # Handle division standings specially
        if market_type == "division_standings" and re.match(r'^\d+(st|nd|rd|th)$', label):
            # Prefer the event participant, then fall back to the market name,
            # which reads "ARI Cardinals - Division Finishing Position".
            team_name = None
            event_id = self.market_to_event.get(market_id)
            if event_id and event_id in self.events_info:
                participants = self.events_info[event_id].get('participants', [])
                if participants:
                    team_name = participants[0].get('name')
            if not team_name and ' - ' in market_name:
                team_name = market_name.split(' - ')[0].strip()
            if team_name:
                result['Subject'] = team_name
                result['Proposition'] = f"{label} Place"
                return result

        # Handle player props with Over/Under
        if market_type == "player_props" and label in ['Over', 'Under']:
            player_name, prop_type = self._split_player_market(market_name)
            if player_name:
                result['Subject'] = player_name
                result['Proposition'] = f"{prop_type} - {label} {points}" if points is not None else f"{prop_type} - {label}"
                return result
        
        # Handle threshold markets (e.g., "2750+")
        if market_type in ["threshold", "rookie_props"] and label.endswith('+'):
            player_name, prop_type = self._split_player_market(market_name)
            result['Subject'] = player_name or "Any Player"
            result['Proposition'] = f"{prop_type} - {label}"
            return result
        
        # Standard Over/Under pattern
        if label in ['Over', 'Under'] and points is not None:
            # Extract subject from market name
            subject = self._extract_subject_from_market(market_name)
            result['Subject'] = subject
            result['Proposition'] = f"{label} {points}"
            return result
        
        # Default handling
        result['Subject'] = label
        result['Proposition'] = market_name
        
        return result
    
    def _split_player_market(self, market_name: str) -> Tuple[Optional[str], str]:
        """
        Split a (already normalised) player market name into (player, prop).
        Handles "Matthew Stafford Regular Season Passing Yards" and the older
        "Matthew Stafford - Passing Yards" shape.
        """
        match = re.match(r'^(.*?)\s+Regular Season\s+(.*)$', market_name, re.IGNORECASE)
        if match:
            return match.group(1).strip(), match.group(2).strip()

        if ' - ' in market_name:
            player, _, prop = market_name.partition(' - ')
            return player.strip(), prop.strip()

        return None, market_name

    def _extract_subject_from_market(self, market_name: str) -> str:
        """Extract subject (team/player) from market name"""
        # Pattern for "Team Name Regular Season Wins"
        patterns = [
            (r'^(.*?)\s+Regular Season', 1),
            (r'^(.*?)\s+-\s+', 1),
            (r'^(.*?)\s+Total', 1),
            (r'^(.*?)\s+to\s+', 1),
        ]
        
        for pattern, group in patterns:
            match = re.match(pattern, market_name, re.IGNORECASE)
            if match:
                subject = match.group(group).strip()
                # Reject boilerplate. League-wide markets such as "Regular Season
                # Total Highest Individual Passing Yards" have no participant, and
                # slicing one out of the prefix produces a meaningless subject.
                if len(subject) > 2 and subject.lower() not in GENERIC_SUBJECTS:
                    return subject

        # If no pattern matches, return the full market name
        return market_name

# --- ENHANCED SCRAPER WITH DYNAMIC PARSING ---
def build_api_url(league_id: str, category_id: str, subcategory_id: str = "") -> str:
    """
    Build the DraftKings feed URL.

    The category endpoint only returns markets for that category's *default*
    subcategory, so any other subcategory has to be requested explicitly.
    """
    url = f"{DK_API_BASE}/leagues/{league_id}/categories/{category_id}"
    if subcategory_id:
        url += f"/subcategories/{subcategory_id}"
    return url

def fetch_dk_feed(league_id: str, category_id: str, subcategory_id: str = "") -> Dict[str, Any]:
    """Fetch and decode a DraftKings feed."""
    response = cffi_requests.get(
        build_api_url(league_id, category_id, subcategory_id),
        impersonate="chrome110",
        timeout=30,
    )
    response.raise_for_status()
    return response.json()

def scrape_and_parse_draftkings(log_queue: queue.Queue, league_id: str, category_id: str,
                                subcategory_id: str, save_raw: bool = False) -> Tuple[pd.DataFrame, str, Dict, Dict]:
    """Enhanced scraper with dynamic structure analysis"""
    log_queue.put(f"Scraping DraftKings API...")
    log_queue.put(f"  League ID: {league_id}, Category ID: {category_id}, Sub-Category ID: {subcategory_id or 'None'}")

    try:
        data = fetch_dk_feed(league_id, category_id, subcategory_id)
        log_queue.put("  Successfully fetched data feed.")

        # Save raw data if requested. Written next to the app rather than the
        # working directory, which is arbitrary when launched from a shortcut.
        if save_raw:
            raw_name = f"raw_data_{category_id}_{subcategory_id or 'all'}.json"
            raw_path = os.path.join(app_data_dir(), raw_name)
            with open(raw_path, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2)
            log_queue.put(f"  Saved raw data to {raw_path}")

        # Analyze structure
        analyzer = StructureAnalyzer(data, log_queue)
        analysis = analyzer.analyze_structure()
        
        # Extract all data structures
        all_markets = data.get('markets', [])
        all_selections = data.get('selections', [])
        all_events = data.get('events', [])
        
        if not all_markets:
            log_queue.put("  No markets found in response.")
            return pd.DataFrame(), "unknown", analysis, data
        
        # Create mappings for enrichment
        markets_info = {market['id']: market for market in all_markets}
        events_info = {event['id']: event for event in all_events}
        
        # Create market to event mapping
        market_to_event = {}
        for market in all_markets:
            if 'eventId' in market:
                market_to_event[market['id']] = market['eventId']
        
        # Filter markets by subcategory if provided
        if subcategory_id:
            filtered_markets = [m for m in all_markets if str(m.get('subcategoryId')) == subcategory_id]
        else:
            filtered_markets = all_markets
            
        filtered_market_ids = {m['id'] for m in filtered_markets}
        
        # Filter selections by market IDs
        filtered_selections = [sel for sel in all_selections if sel.get('marketId') in filtered_market_ids]
        
        if not filtered_selections:
            log_queue.put("  No selections found for the specified criteria.")
            return pd.DataFrame(), "unknown", analysis, data
        
        # Detect market type based on patterns
        market_type = _detect_market_type_from_analysis(analysis, category_id)
        log_queue.put(f"  Detected market type: {market_type}")
        
        # Create enhanced parser with event data
        parser = EnhancedDynamicParser(analysis, markets_info, events_info, market_to_event)
        results = []
        
        for sel in filtered_selections:
            market_id = sel.get('marketId')
            market = markets_info.get(market_id, {})
            parsed = parser.parse_selection(sel, market, market_type)
            results.append(parsed)
        
        if not results:
            log_queue.put("  No valid betting selections parsed.")
            return pd.DataFrame(), market_type, analysis, data
            
        log_queue.put(f"  Parsed {len(results)} betting selections.")
        return pd.DataFrame(results), market_type, analysis, data
        
    except Exception as e:
        log_queue.put(f"ERROR: An error occurred.\nDetails: {e}")
        status = getattr(getattr(e, 'response', None), 'status_code', None)
        if status == 404:
            log_queue.put(
                "  A 404 usually means the category or sub-category ID no longer exists. "
                "Use Tools > List Live Sub-Categories to get the current IDs."
            )
        else:
            log_queue.put(f"Traceback: {traceback.format_exc()}")
        return pd.DataFrame(), "unknown", {}, {}

def _detect_market_type_from_analysis(analysis: Dict[str, Any], category_id: str) -> str:
    """Detect market type from structure analysis"""
    patterns = analysis.get('patterns', {})
    label_counts = patterns.get('label_patterns', {})
    
    # Check label patterns. Labels arrive either as a bare 'Over'/'Under' or with
    # the line folded in ('Over 3949.5'), so both forms have to be counted.
    total_labels = sum(label_counts.values())
    if total_labels > 0:
        over_under_count = sum(
            count for label, count in label_counts.items()
            if re.match(r'^(Over|Under)\b', str(label), re.IGNORECASE)
        )
        over_under_ratio = over_under_count / total_labels
        if over_under_ratio > 0.8:
            # Check if it's player props based on category
            if category_id == "1759":
                return "player_props"
            return "over_under"
        
        ordinal_ratio = sum(label_counts.get(ord, 0) for ord in ['1st', '2nd', '3rd', '4th']) / total_labels
        if ordinal_ratio > 0.8:
            return "division_standings"
        
        # Check for threshold pattern
        threshold_count = sum(1 for label in label_counts if label.endswith('+'))
        if threshold_count > total_labels * 0.5:
            return "threshold"
    
    # Category-based detection
    if category_id == "1759":
        return "player_props"
    elif category_id == "1801":
        return "threshold"  # Rookie props are threshold type
    elif category_id == "820":
        return "division_standings"
    
    return "standard_futures"

# --- SMART PIVOT HANDLER ---
def apply_smart_formatting(df: pd.DataFrame, market_type: str, analysis: Dict) -> pd.DataFrame:
    """
    Apply smart formatting based on market type and structure.
    Over/under markets are pivoted to one row per participant. The primary line is
    taken from DraftKings' own 'main' flag where present, falling back to the line
    priced closest to even money.
    """
    if df.empty:
        return df

    if market_type in ("over_under", "player_props"):
        df = df.copy()

        # 1. Extract bet type (Over/Under) and the betting line from the 'Proposition' column.
        # The regex is improved to handle potential positive/negative signs in the line value.
        extracted_data = df['Proposition'].str.extract(r'(Over|Under)\s+([+-]?[\d.]+)', expand=True)
        df['Bet'] = extracted_data[0]
        df['Line'] = extracted_data[1]

        # Drop any rows where the extraction did not find a valid bet/line.
        df.dropna(subset=['Bet', 'Line'], inplace=True)
        if df.empty:
            return pd.DataFrame()

        # 2. Convert 'Line' and 'Odds' columns to numeric types for calculation.
        # Handles unicode minus signs. Selections can arrive without priced odds
        # (suspended markets), so coerce and drop rather than raising.
        df['Line'] = pd.to_numeric(df['Line'], errors='coerce')
        df['Odds'] = pd.to_numeric(
            df['Odds'].astype(str).str.replace('−', '-', regex=False), errors='coerce'
        )
        df.dropna(subset=['Line', 'Odds'], inplace=True)
        if df.empty:
            return pd.DataFrame()

        # 3. Pivot the data to create pairs of Over/Under odds for each unique line for each team.
        # This gives us all available betting options for each participant.
        line_options = df.pivot_table(
            index=['Subject', 'Line'],
            columns='Bet',
            values='Odds',
            aggfunc='first'  # 'first' is safe here as there's one odd per selection
        ).reset_index()

        # Rename columns for clarity and drop lines that don't have both Over and Under odds.
        line_options.rename(columns={'Over': 'Over Odds', 'Under': 'Under Odds'}, inplace=True)
        line_options.dropna(subset=['Over Odds', 'Under Odds'], inplace=True)

        if line_options.empty:
            return pd.DataFrame() # Return empty if no valid pairs were found

        # 4. Calculate a 'cost' for each line. The main line typically has odds closest
        # to -110, meaning the sum of their absolute values will be the smallest.
        line_options['cost'] = line_options['Over Odds'].abs() + line_options['Under Odds'].abs()

        # 5. Carry over DK's own main-line flag. It is authoritative; the cost heuristic
        # is only a fallback, and it does get the line wrong when an adjacent alternate
        # happens to be priced marginally tighter than the real line.
        if 'Main' in df.columns:
            flags = df.groupby(['Subject', 'Line'])['Main'].any().reset_index()
            line_options = line_options.merge(flags, on=['Subject', 'Line'], how='left')
            line_options['Main'] = line_options['Main'].fillna(False)
        else:
            line_options['Main'] = False

        # 6. For each team ('Subject'), take the flagged main line, falling back to the
        # line with the minimum cost when nothing is flagged.
        line_options = line_options.sort_values(
            ['Subject', 'Main', 'cost'], ascending=[True, False, True]
        )
        main_lines = line_options.groupby('Subject', as_index=False).first()

        # 6. Format the final DataFrame for display.
        main_lines = main_lines.rename(columns={'Subject': 'Participant'})
        final_cols = ['Participant', 'Line', 'Over Odds', 'Under Odds']
        
        # Ensure data types are correct for the final output
        main_lines['Over Odds'] = main_lines['Over Odds'].astype(int)
        main_lines['Under Odds'] = main_lines['Under Odds'].astype(int)

        return main_lines[final_cols].reset_index(drop=True)

    # Return the original dataframe if the market type is not 'over_under'.
    # 'Main' is an internal helper column, so it never reaches the output/CSV.
    return df.drop(columns=['Main'], errors='ignore')

# --- GUI APPLICATION WITH ENHANCED FEATURES ---
class ScraperApp:
    def __init__(self, root):
        self.root = root
        self.root.title(f"DraftKings API Scraper - Dynamic Parser (v{APP_VERSION})")
        self.root.geometry("950x700")
        
        menubar = Menu(root)
        root.config(menu=menubar)
        
        file_menu = Menu(menubar, tearoff=0)
        menubar.add_cascade(label="File", menu=file_menu)
        file_menu.add_command(label="Export Raw Data", command=self.export_raw_data)
        file_menu.add_command(label="View Structure Analysis", command=self.view_structure_analysis)
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=root.quit)
        
        tools_menu = Menu(menubar, tearoff=0)
        menubar.add_cascade(label="Tools", menu=tools_menu)
        tools_menu.add_command(label="Analyze API Structure", command=self.analyze_structure_only)
        tools_menu.add_command(label="List Live Sub-Categories", command=self.list_live_subcategories)

        help_menu = Menu(menubar, tearoff=0)
        menubar.add_cascade(label="Help", menu=help_menu)
        help_menu.add_command(label="Check for Updates...", command=self.check_for_updates)
        help_menu.add_command(label="About", command=self.show_about)
        
        self.notebook = ttk.Notebook(root)
        self.notebook.pack(expand=True, fill='both', padx=10, pady=10)
        
        self.scraper_tab = ttk.Frame(self.notebook)
        self.notebook.add(self.scraper_tab, text='Explorer')
        self.setup_scraper_tab()
        
        self.reference_tab = ttk.Frame(self.notebook)
        self.notebook.add(self.reference_tab, text='ID Reference')
        self.setup_reference_tab()
        
        self.log_queue = queue.Queue()
        self.ui_queue = queue.Queue()
        self.last_analysis = {}
        self.last_raw_data = {}
        self.scraped_df = None
        self.update_in_progress = False
        self.root.after(100, self.process_queue)

        # Clear the executable left behind by a previous update, then look for a
        # new one in the background. Both are silent unless there is something
        # to report, so a GitHub outage never blocks startup.
        cleanup_previous_update()
        if CONFIG.get('check_updates_on_startup', True):
            threading.Thread(target=self._run_update_check, args=(True,), daemon=True).start()

    def setup_scraper_tab(self):
        input_frame = tk.Frame(self.scraper_tab, padx=10, pady=10)
        input_frame.pack(fill=tk.X)
        
        # Input fields
        tk.Label(input_frame, text="League ID:", font=("Helvetica", 10, "bold")).grid(row=0, column=0, padx=5, pady=5, sticky='w')
        self.league_id_var = tk.StringVar(value=CONFIG['default_league_id'])
        tk.Entry(input_frame, textvariable=self.league_id_var, width=20).grid(row=0, column=1, padx=5, sticky='w')
        
        tk.Label(input_frame, text="Category ID:", font=("Helvetica", 10, "bold")).grid(row=1, column=0, padx=5, pady=5, sticky='w')
        self.category_id_var = tk.StringVar(value="")
        tk.Entry(input_frame, textvariable=self.category_id_var, width=20).grid(row=1, column=1, padx=5, sticky='w')
        
        tk.Label(input_frame, text="Sub-Category ID:", font=("Helvetica", 10, "bold")).grid(row=2, column=0, padx=5, pady=5, sticky='w')
        self.subcategory_id_var = tk.StringVar(value="")
        tk.Entry(input_frame, textvariable=self.subcategory_id_var, width=20).grid(row=2, column=1, padx=5, sticky='w')
        
        # Checkbox for saving raw data
        self.save_raw_var = tk.BooleanVar(value=False)
        tk.Checkbutton(input_frame, text="Save raw API response", variable=self.save_raw_var).grid(row=3, column=0, columnspan=2, pady=5)
        
        # Buttons
        button_frame = tk.Frame(input_frame)
        button_frame.grid(row=0, column=2, rowspan=4, padx=(20, 10), sticky='ns')
        
        self.scrape_button = tk.Button(button_frame, text="Grab Data", command=self.start_scraping_thread, 
                                      width=15, bg="#4CAF50", fg="white", font=("Helvetica", 10, "bold"))
        self.scrape_button.pack(pady=2, fill=tk.X)
        
        self.analyze_button = tk.Button(button_frame, text="Analyze Only", command=self.analyze_structure_only, 
                                       width=15, bg="#2196F3", fg="white")
        self.analyze_button.pack(pady=2, fill=tk.X)
        
        self.clear_button = tk.Button(button_frame, text="Clear Log", command=self.clear_log, width=15)
        self.clear_button.pack(pady=2, fill=tk.X)
        
        self.save_button = tk.Button(button_frame, text="Save Results...", command=self.save_results, 
                                    state=tk.DISABLED, width=15)
        self.save_button.pack(pady=2, fill=tk.X)
        
        # Status label
        self.status_label = tk.Label(input_frame, text="Ready to scrape", fg="gray")
        self.status_label.grid(row=4, column=0, columnspan=3, pady=5)
        
        # Log area
        log_frame = tk.Frame(self.scraper_tab, padx=10, pady=5)
        log_frame.pack(fill=tk.BOTH, expand=True)
        
        self.log_widget = scrolledtext.ScrolledText(log_frame, wrap=tk.WORD, state=tk.DISABLED, font=("Courier New", 9))
        self.log_widget.pack(fill=tk.BOTH, expand=True)

    def setup_reference_tab(self):
        ref_frame = tk.Frame(self.reference_tab, padx=10, pady=10)
        ref_frame.pack(fill=tk.BOTH, expand=True)
        
        self.ref_text_widget = scrolledtext.ScrolledText(ref_frame, wrap=tk.WORD, font=("Courier New", 10))
        self.ref_text_widget.pack(fill=tk.BOTH, expand=True)
        
        self.ref_text_widget.tag_config("clickable", foreground="blue", underline=True)
        self.ref_text_widget.tag_config("category", font=("Courier New", 11, "bold"))
        self.ref_text_widget.insert(tk.END, "DRAFTKINGS API CATEGORY REFERENCE\n", "category")
        self.ref_text_widget.insert(tk.END, "="*50 + "\n")
        self.ref_text_widget.insert(tk.END, "League ID for NFL: 88808\n", "category")
        self.ref_text_widget.insert(tk.END, "-"*50 + "\n")
        self.ref_text_widget.insert(tk.END, "Click any blue ID to auto-fill it on the Scraper tab.\n\n")
        
        reference_data = load_and_format_reference_data()
        for category in reference_data:
            cat_name = category['category_name']
            self.ref_text_widget.insert(tk.END, f"{cat_name}\n", "category")
            
            cat_id_match = re.search(r'ID: (\d+)', cat_name)
            if cat_id_match:
                cat_id = cat_id_match.group(1)
                tag_name = f"cat-{cat_id}"
                start_index = self.ref_text_widget.search(cat_id, "end-2l", "end")
                if start_index:
                    self.ref_text_widget.tag_add(tag_name, start_index, f"{start_index}+{len(cat_id)}c")
                    self.ref_text_widget.tag_add("clickable", start_index, f"{start_index}+{len(cat_id)}c")
                    self.ref_text_widget.tag_bind(tag_name, "<Button-1>", self.on_reference_click)
            
            for sub in category['subcategories']:
                self.ref_text_widget.insert(tk.END, f"  • {sub}\n")
                sub_id_match = re.search(r'ID: (\d+)', sub)
                if sub_id_match and cat_id_match:
                    sub_id = sub_id_match.group(1)
                    tag_name = f"sub-{sub_id}-parent-{cat_id}"
                    start_index = self.ref_text_widget.search(sub_id, "end-2l", "end")
                    if start_index:
                        self.ref_text_widget.tag_add(tag_name, start_index, f"{start_index}+{len(sub_id)}c")
                        self.ref_text_widget.tag_add("clickable", start_index, f"{start_index}+{len(sub_id)}c")
                        self.ref_text_widget.tag_bind(tag_name, "<Button-1>", self.on_reference_click)
            
            self.ref_text_widget.insert(tk.END, "\n")
        
        self.ref_text_widget.config(state=tk.DISABLED)

    def on_reference_click(self, event):
        index = self.ref_text_widget.index(f"@{event.x},{event.y}")
        tags = self.ref_text_widget.tag_names(index)
        
        for tag in tags:
            if tag.startswith("cat-"):
                self.category_id_var.set(tag.split('-')[1])
                self.subcategory_id_var.set("")
                self.status_label.config(text="Category ID set", fg="blue")
                break
            elif tag.startswith("sub-"):
                parts = tag.split('-')
                self.category_id_var.set(parts[3])
                self.subcategory_id_var.set(parts[1])
                self.status_label.config(text="Category and Sub-Category IDs set", fg="blue")
                break
        
        self.notebook.select(self.scraper_tab)

    def run_on_ui(self, func):
        """
        Queue a callback to run on the Tk main loop.

        Tkinter is not thread-safe, so worker threads must never touch widgets.
        Note that root.after() is itself a Tcl call and is no safer from a worker
        thread, hence the queue: process_queue drains it on the main thread.
        """
        self.ui_queue.put(func)

    def set_idle_state(self, status_text, status_color):
        """Re-enable the controls and update the status line from any thread."""
        def apply():
            self.scrape_button.config(state=tk.NORMAL, bg="#4CAF50")
            self.analyze_button.config(state=tk.NORMAL)
            self.status_label.config(text=status_text, fg=status_color)
        self.run_on_ui(apply)

    def log_message(self, msg):
        self.log_widget.config(state=tk.NORMAL)
        self.log_widget.insert(tk.END, f"{msg}\n")
        self.log_widget.config(state=tk.DISABLED)
        self.log_widget.see(tk.END)

    def process_queue(self):
        try:
            while True:
                self.log_message(self.log_queue.get_nowait())
        except queue.Empty:
            pass

        # Widget updates handed over by worker threads.
        try:
            while True:
                callback = self.ui_queue.get_nowait()
                try:
                    callback()
                except Exception as e:
                    self.log_message(f"ERROR updating interface: {e}")
        except queue.Empty:
            pass
        finally:
            self.root.after(100, self.process_queue)

    def start_scraping_thread(self):
        self.scrape_button.config(state=tk.DISABLED, bg="#FFA500")
        self.save_button.config(state=tk.DISABLED)
        self.status_label.config(text="Scraping in progress...", fg="orange")
        
        self.log_message("\n" + "="*50)
        self.log_message("--- New Scraping Request ---")
        self.scraped_df = None
        
        league_id = self.league_id_var.get().strip()
        category_id = self.category_id_var.get().strip()
        subcategory_id = self.subcategory_id_var.get().strip()
        save_raw = self.save_raw_var.get()
        
        if not league_id or not category_id:
            self.log_message("ERROR: League ID and Category ID cannot be empty.")
            self.scrape_button.config(state=tk.NORMAL, bg="#4CAF50")
            self.status_label.config(text="Error: Missing required fields", fg="red")
            return
        
        threading.Thread(target=self.run_scraping_logic, 
                        args=(league_id, category_id, subcategory_id, save_raw), 
                        daemon=True).start()

    def run_scraping_logic(self, league_id, category_id, subcategory_id, save_raw):
        raw_df, market_type, analysis, raw_data = scrape_and_parse_draftkings(
            self.log_queue, league_id, category_id, subcategory_id, save_raw
        )

        self.last_analysis = analysis
        self.last_raw_data = raw_data

        if raw_df.empty:
            self.log_queue.put("Scraping finished with no results.")
            if raw_data:
                self.log_queue.put(
                    "Hint: DraftKings rotates its sub-category IDs between seasons. "
                    "Use Tools > List Live Sub-Categories to see the current ones."
                )
            self.set_idle_state("No data found", "red")
            return

        # Apply smart formatting
        self.log_queue.put(f"\nApplying smart formatting for {market_type} market...")
        self.scraped_df = apply_smart_formatting(raw_df, market_type, analysis)

        if self.scraped_df.empty:
            self.log_queue.put("Processing finished with no results.")
            self.set_idle_state("Processing failed", "red")
            return

        self.log_queue.put("\n--- Scraping Complete ---")
        self.log_queue.put(f"Market Type: {market_type}")
        self.log_queue.put(f"Total Rows: {len(self.scraped_df)}")
        self.log_queue.put(f"\n{self.scraped_df.to_string()}")
        self.log_queue.put("="*50 + "\n")

        self.set_idle_state(f"Success! {len(self.scraped_df)} rows retrieved ({market_type})", "green")
        self.run_on_ui(lambda: self.save_button.config(state=tk.NORMAL))

    def analyze_structure_only(self):
        """Run structure analysis without full parsing"""
        league_id = self.league_id_var.get().strip()
        category_id = self.category_id_var.get().strip()
        
        if not league_id or not category_id:
            messagebox.showerror("Error", "League ID and Category ID are required for analysis.")
            return
        
        subcategory_id = self.subcategory_id_var.get().strip()
        self.analyze_button.config(state=tk.DISABLED)
        self.status_label.config(text="Analyzing...", fg="orange")
        self.log_message("\n--- Running Structure Analysis Only ---")
        threading.Thread(target=self._run_analysis_only,
                        args=(league_id, category_id, subcategory_id),
                        daemon=True).start()

    def _run_analysis_only(self, league_id, category_id, subcategory_id=""):
        """Thread function for structure analysis"""
        try:
            # Analyse the same feed a scrape would pull, subcategory included.
            data = fetch_dk_feed(league_id, category_id, subcategory_id)
            self.last_raw_data = data

            analyzer = StructureAnalyzer(data, self.log_queue)
            analysis = analyzer.analyze_structure()
            self.last_analysis = analysis
            
            # Display detailed analysis
            self.log_queue.put("\n--- Detailed Structure Report ---")
            self.log_queue.put(f"Total markets: {len(data.get('markets', []))}")
            self.log_queue.put(f"Total selections: {len(data.get('selections', []))}")
            
            # Show sample selection with all fields
            if data.get('selections'):
                self.log_queue.put("\nSample Selection (first item):")
                sample = data['selections'][0]
                for key, value in sample.items():
                    self.log_queue.put(f"  {key}: {value}")
            
            # Show sample market with all fields
            if data.get('markets'):
                self.log_queue.put("\nSample Market (first item):")
                sample = data['markets'][0]
                for key, value in sample.items():
                    self.log_queue.put(f"  {key}: {value}")
            
            self.log_queue.put("\nAnalysis complete. Use 'View Structure Analysis' menu for full details.")
            self.set_idle_state("Analysis complete", "green")

        except Exception as e:
            self.log_queue.put(f"ERROR during analysis: {e}")
            self.set_idle_state("Analysis failed", "red")

    def list_live_subcategories(self):
        """
        Print the category/sub-category IDs DraftKings is currently serving.
        These rotate between seasons, which is the usual reason a saved ID
        suddenly returns nothing, so this is the fastest way to re-sync.
        """
        league_id = self.league_id_var.get().strip()
        category_id = self.category_id_var.get().strip() or "1286"

        if not league_id:
            messagebox.showerror("Error", "League ID is required.")
            return

        self.log_message("\n--- Fetching live category / sub-category IDs ---")
        threading.Thread(target=self._run_list_subcategories,
                        args=(league_id, category_id),
                        daemon=True).start()

    def _run_list_subcategories(self, league_id, category_id):
        """Thread function for the live ID listing"""
        try:
            # Any category response carries the full cross-category listing.
            data = fetch_dk_feed(league_id, category_id)
            categories = {c['id']: c.get('name', '?') for c in data.get('categories', [])}
            grouped = defaultdict(list)
            for sub in data.get('subcategories', []):
                grouped[sub.get('categoryId')].append(sub)

            if not grouped:
                self.log_queue.put("  No sub-categories returned for this league.")
                self.set_idle_state("No sub-categories found", "red")
                return

            for cat_id in sorted(grouped, key=lambda c: categories.get(c, '')):
                self.log_queue.put(f"\n{categories.get(cat_id, 'Unknown')} (Category ID: {cat_id})")
                for sub in sorted(grouped[cat_id], key=lambda s: s.get('sortOrder', 0)):
                    self.log_queue.put(f"    {sub.get('name', '?')} (ID: {sub.get('id')})")

            self.log_queue.put(f"\nListed {sum(len(v) for v in grouped.values())} sub-categories.")
            self.set_idle_state("Live sub-category IDs listed", "green")

        except Exception as e:
            self.log_queue.put(f"ERROR listing sub-categories: {e}")
            self.set_idle_state("Sub-category listing failed", "red")

    def show_about(self):
        """Version and project information."""
        messagebox.showinfo(
            "About",
            f"DraftKings API Explorer\nVersion {APP_VERSION}\n\n"
            f"https://github.com/{UPDATE_REPO}"
        )

    def check_for_updates(self):
        """Manual update check from the Help menu."""
        if self.update_in_progress:
            messagebox.showinfo("Update", "An update check is already running.")
            return
        self.update_in_progress = True
        self.log_message(f"\n--- Checking for updates (current version {APP_VERSION}) ---")
        threading.Thread(target=self._run_update_check, args=(False,), daemon=True).start()

    def _run_update_check(self, silent):
        """
        Worker thread: ask GitHub what the newest release is.

        `silent` is used for the automatic check at startup, where being offline
        or rate-limited should pass unnoticed rather than raising a dialog.
        """
        try:
            release = fetch_latest_release()
            latest = release.get('tag_name', '')

            if not is_newer_version(latest, APP_VERSION):
                if not silent:
                    self.log_queue.put(f"  You are on the latest version ({APP_VERSION}).")
                    self.run_on_ui(lambda: messagebox.showinfo(
                        "Up to Date", f"You are running the latest version ({APP_VERSION})."
                    ))
                return

            asset = select_exe_asset(release)
            self.log_queue.put(f"  Update available: {latest} (you have {APP_VERSION})")
            self.run_on_ui(lambda: self._prompt_for_update(release, asset, latest))

        except Exception as e:
            # A failed update check must never interrupt normal use.
            self.log_queue.put(f"  Update check failed: {e}")
            if not silent:
                self.run_on_ui(lambda: messagebox.showerror(
                    "Update Check Failed",
                    f"Could not check for updates.\n\n{e}"
                ))
        finally:
            if not silent:
                self.update_in_progress = False

    def _prompt_for_update(self, release, asset, latest):
        """Ask whether to install. Runs on the UI thread."""
        notes = (release.get('body') or '').strip()
        summary = notes.splitlines()[0][:200] if notes else "No release notes provided."

        # Only the packaged build can replace itself; from source, point at git.
        if not getattr(sys, 'frozen', False):
            self.update_in_progress = False
            self.log_queue.put(
                f"  Running from source — pull the latest code instead: {RELEASES_PAGE_URL}"
            )
            if messagebox.askyesno(
                "Update Available",
                f"Version {latest} is available (you have {APP_VERSION}).\n\n{summary}\n\n"
                "You are running from source, so this cannot self-update.\n"
                "Open the releases page?"
            ):
                webbrowser.open(RELEASES_PAGE_URL)
            return

        if not asset:
            self.update_in_progress = False
            if messagebox.askyesno(
                "Update Available",
                f"Version {latest} is available, but it has no Windows executable "
                "attached.\n\nOpen the releases page?"
            ):
                webbrowser.open(RELEASES_PAGE_URL)
            return

        size_mb = (asset.get('size') or 0) / 1048576
        if not messagebox.askyesno(
            "Update Available",
            f"Version {latest} is available (you have {APP_VERSION}).\n\n{summary}\n\n"
            f"Download and install it now? ({size_mb:.1f} MB)\n"
            "The application will restart when it finishes."
        ):
            self.update_in_progress = False
            self.log_queue.put("  Update declined.")
            return

        # Held for the whole download so a second check cannot start one too.
        self.update_in_progress = True
        self.status_label.config(text=f"Downloading update {latest}...", fg="orange")
        threading.Thread(target=self._run_update_download, args=(asset, latest), daemon=True).start()

    def _run_update_download(self, asset, latest):
        """Worker thread: download, verify, then hand back to the UI to install."""
        try:
            path = download_verified_asset(asset, progress=self.log_queue.put)
            self.run_on_ui(lambda: self._finish_update(path, latest))
        except Exception as e:
            self.log_queue.put(f"  Update failed: {e}")
            self.update_in_progress = False
            self.set_idle_state("Update failed", "red")
            self.run_on_ui(lambda: messagebox.showerror(
                "Update Failed",
                f"The update could not be installed.\n\n{e}\n\n"
                f"You can download it manually from:\n{RELEASES_PAGE_URL}"
            ))

    def _finish_update(self, path, latest):
        """Swap in the verified download and relaunch. Runs on the UI thread."""
        try:
            apply_update_and_restart(path)
        except Exception as e:
            self.update_in_progress = False
            self.log_queue.put(f"  Could not replace the executable: {e}")
            self.set_idle_state("Update failed", "red")
            if messagebox.askyesno(
                "Update Failed",
                f"Version {latest} was downloaded and verified, but the running "
                f"program could not be replaced.\n\n{e}\n\n"
                "This is usually antivirus holding the file open.\n"
                "Open the releases page to install it manually?"
            ):
                webbrowser.open(RELEASES_PAGE_URL)
            return

        # The replacement is already starting; this instance must release the file.
        self.root.destroy()
        sys.exit(0)

    def view_structure_analysis(self):
        """View the last structure analysis in a new window"""
        if not self.last_analysis:
            messagebox.showinfo("No Analysis", "No structure analysis available. Run a scrape or analysis first.")
            return
        
        # Create new window
        analysis_window = tk.Toplevel(self.root)
        analysis_window.title("Structure Analysis Details")
        analysis_window.geometry("600x500")
        
        # Create text widget with scrollbar
        text_frame = tk.Frame(analysis_window)
        text_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        
        text_widget = scrolledtext.ScrolledText(text_frame, wrap=tk.WORD, font=("Courier New", 10))
        text_widget.pack(fill=tk.BOTH, expand=True)
        
        # Display analysis
        text_widget.insert(tk.END, "=== API STRUCTURE ANALYSIS ===\n\n")
        
        # Market fields
        if 'market_fields' in self.last_analysis:
            fields_info = self.last_analysis['market_fields']
            text_widget.insert(tk.END, "MARKET FIELDS:\n")
            text_widget.insert(tk.END, f"Fields: {', '.join(fields_info.get('common_fields', []))}\n\n")
            
            text_widget.insert(tk.END, "Sample values:\n")
            for field, samples in fields_info.get('sample_values', {}).items():
                text_widget.insert(tk.END, f"  {field}: {samples[0] if samples else 'N/A'}\n")
            text_widget.insert(tk.END, "\n")
        
        # Selection fields
        if 'selection_fields' in self.last_analysis:
            fields_info = self.last_analysis['selection_fields']
            text_widget.insert(tk.END, "SELECTION FIELDS:\n")
            text_widget.insert(tk.END, f"Fields: {', '.join(fields_info.get('common_fields', []))}\n\n")
            
            text_widget.insert(tk.END, "Sample values:\n")
            for field, samples in fields_info.get('sample_values', {}).items():
                text_widget.insert(tk.END, f"  {field}: {samples[:2]}\n")
            text_widget.insert(tk.END, "\n")
        
        # Patterns
        if 'patterns' in self.last_analysis:
            patterns = self.last_analysis['patterns']
            text_widget.insert(tk.END, "DETECTED PATTERNS:\n")
            
            label_patterns = patterns.get('label_patterns', {})
            if label_patterns:
                text_widget.insert(tk.END, "Label distribution:\n")
                for label, count in sorted(label_patterns.items(), key=lambda x: x[1], reverse=True)[:10]:
                    text_widget.insert(tk.END, f"  {label}: {count} occurrences\n")
            
            text_widget.insert(tk.END, f"\nHas points field: {patterns.get('has_points', False)}\n")
            text_widget.insert(tk.END, f"Has participant fields: {patterns.get('has_participants', False)}\n")
        
        text_widget.config(state=tk.DISABLED)
        
        # Add close button
        close_button = tk.Button(analysis_window, text="Close", command=analysis_window.destroy)
        close_button.pack(pady=10)

    def export_raw_data(self):
        """Export the raw API response from the most recent fetch"""
        if not self.last_raw_data:
            messagebox.showinfo("No Data", "No raw data available. Run a scrape or analysis first.")
            return

        filepath = filedialog.asksaveasfilename(
            defaultextension=".json",
            filetypes=[("JSON files", "*.json")],
            title="Export Raw API Data"
        )

        if not filepath:
            self.log_message("Raw export cancelled.")
            return

        try:
            with open(filepath, 'w', encoding='utf-8') as f:
                json.dump(self.last_raw_data, f, indent=2)
            self.log_message(f"\nExported raw API response to: {filepath}")
            messagebox.showinfo("Success", f"Raw data exported to:\n{filepath}")
        except Exception as e:
            self.log_message(f"ERROR exporting raw data: {e}")
            messagebox.showerror("Error", f"Could not export raw data.\n\n{e}")

    def save_results(self):
        if self.scraped_df is None or self.scraped_df.empty:
            messagebox.showerror("Error", "No data to save.")
            return
        
        filepath = filedialog.asksaveasfilename(
            defaultextension=".csv",
            filetypes=[("CSV files", "*.csv"), ("Excel files", "*.xlsx")],
            title="Save Scraped Data"
        )
        
        if not filepath:
            self.log_message("Save operation cancelled.")
            return
        
        try:
            if filepath.endswith('.xlsx'):
                self.scraped_df.to_excel(filepath, index=False)
            else:
                self.scraped_df.to_csv(filepath, index=False, encoding='utf-8')

            self.log_message(f"\nSuccessfully saved results to: {filepath}")
            messagebox.showinfo("Success", f"Data saved successfully to:\n{filepath}")
            self.status_label.config(text=f"Saved to {os.path.basename(filepath)}", fg="green")
        except Exception as e:
            self.log_message(f"ERROR saving file: {e}")
            messagebox.showerror("Error", f"Could not save the file.\n\n{e}")
            messagebox.showerror("Save Error", f"An error occurred: {e}")
    
    def clear_log(self):
        self.log_widget.config(state=tk.NORMAL)
        self.log_widget.delete('1.0', tk.END)
        self.log_widget.config(state=tk.DISABLED)
        self.save_button.config(state=tk.DISABLED)
        self.scraped_df = None
        self.last_analysis = {}
        self.status_label.config(text="Log cleared", fg="gray")
        self.log_message("--- Log Cleared ---")

if __name__ == "__main__":
    root = tk.Tk()
    app = ScraperApp(root)
    root.mainloop()
