# -*- coding: utf-8 -*-

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin
import xbmcvfs
import hashlib
import difflib
from .functions import *
# MODIFICARE: Am eliminat importul 'streams'
from resources.lib import torrents
import re
import json
import threading

from resources.functions import __settings__, ROOT

# MODIFICARE: Am eliminat listele __all__ si __disabled__ pentru streams.
# Pastram doar listele pentru torenti.
__alltr__ = [x for x in torrents.torrentsites if __settings__.getSetting(x) != 'false']
__disabledtr__ = [x for x in torrents.torrentsites if __settings__.getSetting(x) == 'false']

try:
    __handle__ = int(sys.argv[1])
    xbmcplugin.setContent(__handle__, 'movies')
except: pass

class player():
        
    def run(self, urls, item, params, link):
        try: __handle__ = int(sys.argv[1])
        except: pass
        landing = ''
        subtitrare = ''
        try:
            seek_time = params.get('info').get('seek_time')
        except: seek_time = None
        if params.get('landing'): 
            landing = params.get('landing')
            params.update({'link': landing, 'switch' : 'get_links'})
        if link == urls or params.get('subtitrare'):
            if params.get('subtitrare'):
                subtitrare = get_sub(unquote(params.get('subtitrare')), unquote(landing), '1')
        else: subtitrare = get_sub(link, unquote(landing))
        
        # item.setInfo('video', {'Cast': [unquot(str(params))]})
        # item.setProperty('mrsp.data', unquot(str(params)))
        # ===== START MODIFICARE: Folosire Window Property (pentru stream-uri) =====
        # Stocăm datele într-o proprietate a ferestrei principale (ID 10000).
        # Aceasta este o metodă sigură de a pasa informații către serviciu.
        xbmcgui.Window(10000).setProperty('mrsp.data', str(params))
        # ===== SFÂRȘIT MODIFICARE =====
        
        item.setProperty('isPlayable', 'true')
        try:
            item.setPath(urls)
        except:
            item.setPath(str(urls))
        item.setMimeType('mime/x-type')
        try: 
            item.setContentLookup(False)
        except: pass
        try:
            if subtitrare:
                item.setSubtitles([subtitrare])
        except: pass
        xbmcplugin.setResolvedUrl(__handle__, True, listitem=item)
        if seek_time:
            try:
                i=0
                while not xbmc.Monitor().abortRequested() and not xbmc.Player().isPlaying() and i < 450:
                    xbmc.sleep(1000)
                    i += 1
                xbmc.Player().seekTime(float(seek_time) - 30)
            except: pass


class Core:
    __scriptname__ = __settings__.getAddonInfo('name')
    ROOT = __settings__.getAddonInfo('path')
    scrapers = os.path.join(ROOT, 'resources', 'lib', 'scrapers')
    if scrapers not in sys.path: sys.path.append(scrapers)
    torrents = os.path.join(ROOT, 'resources', 'lib', 'torrent')
    if torrents not in sys.path: sys.path.append(torrents)
    create_tables()
    
    # ===== INCEPUT MODIFICARE =====
    # Variabilă de clasă pentru a păstra informațiile Kodi în sesiunea curentă
    _kodi_context = {'dbtype': None, 'dbid': None, 'path': None}
    # ===== SFARSIT MODIFICARE =====
    
    #check_one_db()
    if xbmc.getCondVisibility('System.HasAddon(plugin.video.youtube)'): youtube = '1'
    else: youtube = '0'
    
    # MODIFICARE: Fortam tipul de cautare si sursa strict pe torenti ('torrs')
    # Am eliminat verificarile pentru 'searchtype' si 'torrs' din setari
    sstype = 'torrs'
    
    context_trakt_search_mode = __settings__.getSetting('context_trakt_search_mode')

    def _set_video_info_from_dict(self, list_item, info_dict):
        """
        Setează metadatele video pe un ListItem folosind metoda modernă InfoTagVideo.
        Acest lucru evită avertismentul de depreciere și gestionează corect cheile.
        """
        if not isinstance(info_dict, dict):
            return

        try:
            video_tag = list_item.getVideoInfoTag()

            # Informații esențiale pentru seriale
            if 'TVShowTitle' in info_dict and info_dict['TVShowTitle']:
                video_tag.setTvShowTitle(str(info_dict['TVShowTitle']))
            if 'Season' in info_dict and info_dict['Season'] is not None:
                video_tag.setSeason(int(info_dict['Season']))
            if 'Episode' in info_dict and info_dict['Episode'] is not None:
                video_tag.setEpisode(int(info_dict['Episode']))

            # Informații generale
            if 'Title' in info_dict and info_dict['Title']:
                video_tag.setTitle(str(info_dict['Title']))
            if 'Plot' in info_dict and info_dict['Plot']:
                video_tag.setPlot(str(info_dict['Plot']))
            if 'Year' in info_dict and info_dict['Year']:
                video_tag.setYear(int(info_dict['Year']))
            
            if 'Genre' in info_dict and info_dict['Genre']:
                genre_data = info_dict['Genre']
                genre_list = []
                if isinstance(genre_data, str):
                    cleaned_str = genre_data.strip("[]'\" ")
                    genre_list = [g.strip() for g in cleaned_str.split(',')]
                elif isinstance(genre_data, list):
                    genre_list = genre_data
                
                if genre_list:
                    video_tag.setGenres(genre_list)

            if 'Duration' in info_dict and info_dict['Duration']:
                video_tag.setDuration(int(info_dict['Duration']))
            if 'Rating' in info_dict and info_dict['Rating']:
                video_tag.setRating(float(info_dict['Rating']))
            if 'Votes' in info_dict and info_dict['Votes']:
                video_tag.setVotes(str(info_dict['Votes']))
            if 'mpaa' in info_dict and info_dict['mpaa']:
                video_tag.setMpaa(str(info_dict['mpaa']))
            if 'imdbnumber' in info_dict and info_dict['imdbnumber']:
                video_tag.setIMDBNumber(str(info_dict['imdbnumber']))
            
            # --- AICI ESTE CORECȚIA PRINCIPALĂ ---
            # Setarea 'playcount' este metoda corectă pentru a indica statusul "vizionat".
            # Skin-ul va afișa automat iconița corespunzătoare.
            if 'playcount' in info_dict and info_dict['playcount'] is not None:
                video_tag.setPlaycount(int(info_dict['playcount']))
            
            # Am eliminat complet secțiunea pentru 'setOverlay', deoarece nu există și
            # este redundantă atunci când 'playcount' este setat.

        except (ValueError, TypeError) as e:
            log(f"Eroare la setarea InfoTagVideo: {e}. Verificati tipul de date.")
        except Exception as e:
            log(f"Eroare necunoscuta in _set_video_info_from_dict: {e}")

    def _set_video_info_modern(self, listitem, info_dict):
        """
        Setează informațiile video folosind InfoTagVideo (Kodi 20+)
        Cu fallback pentru versiuni mai vechi.
        """
        if not info_dict:
            return
            
        try:
            info_tag = listitem.getVideoInfoTag()
            
            # Mapare chei comune
            if info_dict.get('Title'):
                info_tag.setTitle(str(info_dict['Title']))
            if info_dict.get('OriginalTitle'):
                info_tag.setOriginalTitle(str(info_dict['OriginalTitle']))
            if info_dict.get('Plot'):
                info_tag.setPlot(str(info_dict['Plot']))
            if info_dict.get('Tagline'):
                info_tag.setTagLine(str(info_dict['Tagline']))
            if info_dict.get('Year'):
                try: info_tag.setYear(int(info_dict['Year']))
                except: pass
            if info_dict.get('Rating'):
                try: info_tag.setRating(float(info_dict['Rating']))
                except: pass
            if info_dict.get('Duration') or info_dict.get('duration'):
                try: info_tag.setDuration(int(info_dict.get('Duration') or info_dict.get('duration')))
                except: pass
            if info_dict.get('Genre'):
                genre = info_dict['Genre']
                if isinstance(genre, str):
                    info_tag.setGenres([g.strip() for g in genre.split(',')])
                elif isinstance(genre, list):
                    info_tag.setGenres(genre)
            if info_dict.get('Director'):
                director = info_dict['Director']
                if isinstance(director, str):
                    info_tag.setDirectors([d.strip() for d in director.split(',')])
                elif isinstance(director, list):
                    info_tag.setDirectors(director)
            if info_dict.get('Writer'):
                writer = info_dict['Writer']
                if isinstance(writer, str):
                    info_tag.setWriters([w.strip() for w in writer.split(',')])
                elif isinstance(writer, list):
                    info_tag.setWriters(writer)
            if info_dict.get('Studio'):
                studio = info_dict['Studio']
                if isinstance(studio, str):
                    info_tag.setStudios([studio])
                elif isinstance(studio, list):
                    info_tag.setStudios(studio)
            if info_dict.get('TVShowTitle'):
                info_tag.setTvShowTitle(str(info_dict['TVShowTitle']))
            if info_dict.get('Season'):
                try: info_tag.setSeason(int(info_dict['Season']))
                except: pass
            if info_dict.get('Episode'):
                try: info_tag.setEpisode(int(info_dict['Episode']))
                except: pass
            if info_dict.get('Premiered'):
                info_tag.setPremiered(str(info_dict['Premiered']))
            if info_dict.get('MPAA'):
                info_tag.setMpaa(str(info_dict['MPAA']))
            if info_dict.get('Country'):
                country = info_dict['Country']
                if isinstance(country, str):
                    info_tag.setCountries([country])
                elif isinstance(country, list):
                    info_tag.setCountries(country)
                    
            # IMDb Number
            if info_dict.get('imdbnumber'):
                info_tag.setIMDBNumber(str(info_dict['imdbnumber']))
            elif info_dict.get('IMDBNumber'):
                info_tag.setIMDBNumber(str(info_dict['IMDBNumber']))
            elif info_dict.get('imdb_id'):
                info_tag.setIMDBNumber(str(info_dict['imdb_id']))
                
            # UniqueIDs
            uids = {}
            if info_dict.get('tmdb_id'):
                uids['tmdb'] = str(info_dict['tmdb_id'])
            if info_dict.get('imdb_id'):
                uids['imdb'] = str(info_dict['imdb_id'])
            if info_dict.get('imdbnumber'):
                uids['imdb'] = str(info_dict['imdbnumber']).replace('tt', '')
            if info_dict.get('tvdb_id'):
                uids['tvdb'] = str(info_dict['tvdb_id'])
            if uids:
                info_tag.setUniqueIDs(uids)
                
        except AttributeError:
            # Fallback pentru Kodi < 20 (nu are getVideoInfoTag)
            safe_keys = ['Title', 'OriginalTitle', 'Plot', 'Year', 'Rating', 'Duration', 
                         'Genre', 'Director', 'Writer', 'TVShowTitle', 'Season', 'Episode', 
                         'imdbnumber', 'Premiered', 'MPAA', 'Tagline', 'Studio', 'Country',
                         'size', 'Votes', 'Top250', 'Trailer', 'PlayCount', 'LastPlayed']
            safe_info = {}
            for k, v in info_dict.items():
                if k in safe_keys and v is not None:
                    safe_info[k] = v
            if safe_info:
                listitem.setInfo('video', safe_info)
        except Exception as e:
            # Fallback generic
            log('[MRSP-CORE] Eroare _set_video_info_modern: %s' % str(e))


    def _get_trakt_watched_cache(self):
        import time
        import json
        import xbmcgui
        import xbmc
        win = xbmcgui.Window(10000)
        
        cache_time = win.getProperty('mrsp.trakt.watched.time')
        current_time = time.time()
        
        if cache_time and current_time - float(cache_time) < 900:
            try:
                m_tmdb = set(json.loads(win.getProperty('mrsp.trakt.watched.movies.tmdb')))
                m_imdb = set(json.loads(win.getProperty('mrsp.trakt.watched.movies.imdb')))
                s_tmdb = json.loads(win.getProperty('mrsp.trakt.watched.shows.tmdb'))
                s_imdb = json.loads(win.getProperty('mrsp.trakt.watched.shows.imdb'))
                s_aired = json.loads(win.getProperty('mrsp.trakt.watched.shows.aired'))
                return m_tmdb, m_imdb, s_tmdb, s_imdb, s_aired
            except:
                pass

        xbmc.log("### [MRSP-TRAKT] Descarcam istoricul Trakt...", xbmc.LOGINFO)
        win.setProperty('mrsp.trakt.watched.time', str(current_time))
        
        m_tmdb, m_imdb = set(), set()
        s_tmdb, s_imdb = {}, {}
        s_aired = {}
        
        try:
            from resources import trakt
            if trakt.getTraktCredentialsInfo():
                # Trakt API breaking change (30 Jun 2026): must paginate all watched endpoints
                movies = trakt.getTraktAsJsonPaginated('/users/me/watched/movies')
                if movies and isinstance(movies, list):
                    for m in movies:
                        ids = m.get('movie', {}).get('ids', {})
                        if ids.get('tmdb'): m_tmdb.add(str(ids['tmdb']))
                        if ids.get('imdb'): m_imdb.add(str(ids['imdb']))
                
                # extended=progress required per-episode data since Trakt API change
                shows = trakt.getTraktAsJsonPaginated('/users/me/watched/shows?extended=progress')
                if shows and isinstance(shows, list):
                    for s in shows:
                        ids = s.get('show', {}).get('ids', {})
                        t_id = str(ids.get('tmdb', ''))
                        i_id = str(ids.get('imdb', ''))
                        
                        # Salvăm aired_episodes pentru bifa pe tvshow
                        aired = s.get('show', {}).get('aired_episodes', 0)
                        if t_id and aired: s_aired[t_id] = aired
                        if i_id and aired: s_aired[i_id] = aired
                        
                        seasons = s.get('seasons', [])
                        e_dict = {}
                        for season in seasons:
                            s_num = str(season.get('number', ''))
                            e_dict[s_num] = [str(e.get('number', '')) for e in season.get('episodes', [])]
                            
                        if t_id: s_tmdb[t_id] = e_dict
                        if i_id: s_imdb[i_id] = e_dict

                win.setProperty('mrsp.trakt.watched.movies.tmdb', json.dumps(list(m_tmdb)))
                win.setProperty('mrsp.trakt.watched.movies.imdb', json.dumps(list(m_imdb)))
                win.setProperty('mrsp.trakt.watched.shows.tmdb', json.dumps(s_tmdb))
                win.setProperty('mrsp.trakt.watched.shows.imdb', json.dumps(s_imdb))
                win.setProperty('mrsp.trakt.watched.shows.aired', json.dumps(s_aired))
                xbmc.log("### [MRSP-TRAKT] Memorie Cache actualizata cu succes.", xbmc.LOGINFO)
        except Exception as e:
            xbmc.log("### [MRSP-TRAKT] EROARE la descarcarea Trakt: %s" % str(e), xbmc.LOGERROR)
            
        return m_tmdb, m_imdb, s_tmdb, s_imdb, s_aired

    def _check_trakt_playcount(self, tmdb_id, imdb_id, mediatype, season=None, episode=None, ep_count=None):
        try:
            import xbmc
            m_tmdb, m_imdb, s_tmdb, s_imdb, s_aired = self._get_trakt_watched_cache()
            
            t_id = str(tmdb_id) if tmdb_id else None
            i_id = str(imdb_id) if imdb_id else None
            
            if not mediatype:
                if season is not None: mediatype = 'season'
                else: mediatype = 'movie'

            if mediatype == 'movie':
                if t_id and t_id in m_tmdb: return 1
                if i_id and i_id in m_imdb: return 1
                
            elif mediatype == 'episode':
                s_str = str(season) if season is not None else None
                e_str = str(episode) if episode is not None else None
                if s_str and e_str:
                    if t_id and t_id in s_tmdb:
                        if s_str in s_tmdb[t_id] and e_str in s_tmdb[t_id][s_str]: return 1
                    if i_id and i_id in s_imdb:
                        if s_str in s_imdb[i_id] and e_str in s_imdb[i_id][s_str]: return 1
                        
            elif mediatype == 'season':
                s_str = str(season) if season is not None else None
                if s_str and ep_count: 
                    watched_count = 0
                    if t_id and t_id in s_tmdb and s_str in s_tmdb[t_id]:
                        watched_count = len(s_tmdb[t_id][s_str])
                    elif i_id and i_id in s_imdb and s_str in s_imdb[i_id]:
                        watched_count = len(s_imdb[i_id][s_str])
                    
                    if watched_count > 0:
                        try:
                            if watched_count >= int(ep_count): return 1
                        except: pass

            elif mediatype == 'tvshow':
                # Numărăm câte episoade sunt vizionate pe Trakt
                total_watched = 0
                if t_id and t_id in s_tmdb:
                    total_watched = sum(len(eps) for eps in s_tmdb[t_id].values())
                elif i_id and i_id in s_imdb:
                    total_watched = sum(len(eps) for eps in s_imdb[i_id].values())
                
                if total_watched == 0:
                    return 0
                
                # Luăm aired_episodes: din parametru sau din cache-ul Trakt
                aired = ep_count
                if not aired:
                    aired = s_aired.get(t_id or '') or s_aired.get(i_id or '') or 0
                
                try:
                    if int(aired) > 0 and total_watched >= int(aired):
                        return 1
                except: pass
                        
        except Exception as e:
            import xbmc
            xbmc.log("### [MRSP-TRAKT] Eroare verificare: %s" % str(e), xbmc.LOGERROR)
        return 0

    def RecentsSubMenu(self, params={}):
        listings = []
        # MODIFICARE START: Toate butoanele isFolder=False pentru a rula ca script si a arata doar fereastra POV
        listings.append(self.drawItem(title = '[B][COLOR white]Recente sortate după seederi [/COLOR][/B]',
                                      action = 'recents',
                                      link = {'Rtype': 'torrs', 'Sortby': 'seed'},
                                      image = recents_icon,
                                      isFolder = False)) # Adaugat isFolder=False
        listings.append(self.drawItem(title = '[B][COLOR white]Recente sortate după mărime [/COLOR][/B]',
                                      action = 'recents',
                                      link = {'Rtype': 'torrs', 'Sortby': 'size'},
                                      image = recents_icon,
                                      isFolder = False)) # Adaugat isFolder=False
        listings.append(self.drawItem(title = '[B][COLOR white]Recente sortate după nume [/COLOR][/B]',
                                      action = 'recents',
                                      link = {'Rtype': 'torrs', 'Sortby': 'name'},
                                      image = recents_icon,
                                      isFolder = False)) # Adaugat isFolder=False
        listings.append(self.drawItem(title = '[B][COLOR white]Recente grupate pe site-uri [/COLOR][/B]',
                                      action = 'recents',
                                      link = {'Rtype': 'torrs', 'Sortby': 'site'},
                                      image = recents_icon,
                                      isFolder = False)) # Adaugat isFolder=False
        # MODIFICARE END
        
        xbmcplugin.setContent(int(sys.argv[1]), '')
        xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
        xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)

    def TorrentsMenu(self, params={}):
        listings =[]
        
        if self.sstype == 'torrs':
            # Meniuri principale (TMDb, Trakt, Cinemagia) mutate sus
            img_tmdb = os.path.join(media, 'tmdb.png') 
            if not os.path.exists(img_tmdb): img_tmdb = search_icon # Fallback
            
            listings.append(self.drawItem(title = '[B][COLOR FF00CED1]TMDb (Filme & Seriale)[/COLOR][/B]',
                                          action = 'openTMDB',
                                          link = {},
                                          image = img_tmdb))
                                          
            
            listings.append(self.drawItem(title = '[B][COLOR FF00CED1]Căutare (Film & Serial)[/COLOR][/B]',
                                          action = 'tmdbSearchMenu',
                                          link = {},
                                          image = search_icon,
                                          isFolder = True))
            
            img_trakt = os.path.join(media, 'trakt.png')
            listings.append(self.drawItem(title = '[B][COLOR pink]Trakt[/COLOR][/B]',
                                          action = 'openTrakt',
                                          link = {},
                                          image = img_trakt))
        
            img_cinemagia = os.path.join(media, 'cinemagia.png')
            listings.append(self.drawItem(title = '[B][COLOR lightskyblue]Cinemagia[/COLOR][/B]',
                                          action = 'openCinemagia',
                                          link = {},
                                          image = img_cinemagia))

        # Recente
        listings.append(self.drawItem(title = '[B][COLOR FF6AFB92]Recente Provideri[/COLOR][/B]',
                                      action = 'RecentsSubMenu',
                                      link = {},
                                      image = recents_icon))
        
        # Cautare
        # MODIFICARE: Adaugam isFolder=True pentru a deschide meniul de istoric
        listings.append(self.drawItem(title = '[B][COLOR yellow]Căutare Torrente[/COLOR][/B]',
                                      action = 'searchSites',
                                      link = {'Stype': 'torrs'},
                                      image = search_icon,
                                      isFolder = True))
                                      
        if self.sstype == 'torrs':
            # Favorite
            listings.append(self.drawItem(title = '[B][COLOR FFFF69B4]Torrente Favorite[/COLOR][/B]',
                                          action = 'favorite',
                                          link = {'site': 'site', 'favorite': 'print'},
                                          image = fav_icon,
                                          isFolder = False)) # MODIFICAT
            
            # Vazute
            listings.append(self.drawItem(title = '[B][COLOR red]Torrente Văzute[/COLOR][/B]',
                                          action = 'watched',
                                          link = {'watched': 'list'},
                                          image = seen_icon,
                                          isFolder = False)) # MODIFICAT
        
        # Tools - Torrent Client Browser
        tcb = xbmcgui.ListItem('[B][COLOR white]Torrent client browser[/COLOR][/B]')
        tcb.setArt({'thumb': torrclient_icon, 'icon': torrclient_icon, 'poster': torrclient_icon})
        listings.append(('%s?action=OpenT&Tmode=opentclient&Turl=abcd' % (sys.argv[0]), tcb, False))
        
        # Tools - Libtorrent Browser
        if torrenter: 
            lb = xbmcgui.ListItem('[B][COLOR white]Libtorrent browser[/COLOR][/B]')
            lb.setArt({'thumb': torrclient_icon, 'icon': torrclient_icon, 'poster': torrclient_icon})
            listings.append(('%s?action=OpenT&Tmode=opentbrowser&Turl=abcd' % (sys.argv[0]), lb, False))
            
        # Tools - Intern Torrent
        tcb2 = xbmcgui.ListItem('[B][COLOR white]Intern Torrent[/COLOR][/B]')
        tcb2.setArt({'thumb': torrclient_icon, 'icon': torrclient_icon, 'poster': torrclient_icon})
        listings.append(('%s?action=OpenT&Tmode=opentintern&Turl=abcd' % (sys.argv[0]), tcb2, False))
        
        # Setari
        settings_icon = os.path.join(media, 'settings.png')
        if self.sstype == 'torrs':
            set1 = xbmcgui.ListItem('[B][COLOR white]Setări[/COLOR][/B]')
            set1.setArt({'icon': settings_icon, 'thumb': settings_icon, 'poster': settings_icon})
            listings.append(('%s?action=openSettings' % (sys.argv[0]), set1, False))
            
        set2 = xbmcgui.ListItem('[B][COLOR white]Setări Torrent2http[/COLOR][/B]')
        set2.setArt({'icon': settings_icon, 'thumb': settings_icon, 'poster': settings_icon})
        listings.append(('%s?action=openSettings&script=torrent2http' % (sys.argv[0]), set2, False))
        
        # Site-uri active
        for torr in __alltr__:
            cm = []
            imp = torrents.torrnames.get(torr)
            name = imp.get('nume')
            thumb_site = imp.get('thumb')
            params = {'site': torr}
            seedmrsp = getSettingAsBool('%sseedmrsp' % torr)
            seedtransmission = getSettingAsBool('%sseedtransmission' % torr)
            
            cm.append(self.CM('disableSite', 'disable', nume=torr))
            
            # Logica de afisare a numelui si culorii
            if seedmrsp or seedtransmission:
                params['info'] = {'Plot': 'Seeding cu %s activat' % ('MRSP' if seedmrsp else 'Transmission')}
                # Daca e la seed, il lasam lightblue pentru a se distinge, dar Bold
                name = '[B][COLOR lightskyblue]%s[/COLOR][/B]' % name
            else:
                params['info'] = {'Plot': 'Seeding dezactivat'}
                # Culoarea ceruta: FFFDBD01 (Gold) si Bold
                name = '[B][COLOR FFFDBD01]%s[/COLOR][/B]' % name

            if not seedtransmission:
                cm.append(('%s seed MRSP' % ('Dezactivează' if seedmrsp else 'Activează'), 'RunPlugin(%s?action=setTorrent&setTorrent=%s&site=%s&value=%s)' % (sys.argv[0], 'seedmrsp', torr, 'false' if seedmrsp else 'true')))
            if not seedmrsp:
                cm.append(('%s seed Transmission' % ('Dezactivează' if seedtransmission else 'Activează'), 'RunPlugin(%s?action=setTorrent&setTorrent=%s&site=%s&value=%s)' % (sys.argv[0], 'seedtransmission', torr, 'false' if seedtransmission else 'true')))
            
            listings.append(self.drawItem(title = name,
                                          action = 'openMenu',
                                          link = params,
                                          image = thumb_site,
                                          contextMenu = cm))
        
        # Site-uri dezactivate (eliminate din lista conform cererii anterioare)
        
        xbmcplugin.setContent(int(sys.argv[1]), '')
        xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
        xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)

    def authTrakt(self, params={}):
        from . import trakt
        trakt.authTrakt()
        
    def testTrakt(self, params={}):
        from . import trakt
        get = params.get
        imdb = get('testTrakt')
        if imdb:
            trakt.addShowToWtachlist(imdb)
    
    def _update_kodi_library_watchstatus(self, mediatype, action, tmdb_id, season=None, episode=None):
        """Sincronizează bifa manuală din MRSP Lite direct în librăria Kodi."""
        try:
            import json
            import xbmc
            import threading
            
            def _run_update():
                playcount = 1 if action == 'watched' else 0
                
                # Determinăm metoda de căutare principală
                if mediatype in ['movie', 'movies']:
                    method = 'VideoLibrary.GetMovies'
                else:
                    method = 'VideoLibrary.GetTVShows'
                
                req = {"jsonrpc": "2.0", "method": method, "params": {"properties": ["uniqueid"]}, "id": 1}
                res = json.loads(xbmc.executeJSONRPC(json.dumps(req)))
                items = res.get('result', {}).get('movies' if mediatype in ['movie', 'movies'] else 'tvshows', [])
                
                if not items: return
                
                found_item = None
                for item in items:
                    uids = item.get('uniqueid', {})
                    if tmdb_id and (str(uids.get('tmdb')) == str(tmdb_id) or str(uids.get('default')) == str(tmdb_id)):
                        found_item = item
                        break
                        
                if not found_item: return
                
                # Cazul 1: Un singur episod
                if mediatype == 'episode' or (season is not None and episode is not None):
                    tvshowid = found_item['tvshowid']
                    ep_req = {
                        "jsonrpc": "2.0", "method": "VideoLibrary.GetEpisodes", 
                        "params": {"tvshowid": tvshowid, "season": int(season), "properties": ["episode"], "filter": {"field": "episode", "operator": "is", "value": str(episode)}}, "id": 1
                    }
                    ep_res = json.loads(xbmc.executeJSONRPC(json.dumps(ep_req)))
                    episodes = ep_res.get('result', {}).get('episodes', [])
                    if not episodes: return
                    target_id = episodes[0]['episodeid']
                    
                    xbmc.executeJSONRPC(json.dumps({"jsonrpc": "2.0", "method": "VideoLibrary.SetEpisodeDetails", "params": {"episodeid": target_id, "playcount": playcount}, "id": 1}))
                    if playcount == 1:
                        xbmc.executeJSONRPC(json.dumps({"jsonrpc": "2.0", "method": "VideoLibrary.SetEpisodeDetails", "params": {"episodeid": target_id, "resume": {"position": 0}}, "id": 1}))
                        
                # Cazul 2: Un sezon întreg
                elif mediatype == 'season' and season is not None:
                    tvshowid = found_item['tvshowid']
                    ep_req = {
                        "jsonrpc": "2.0", "method": "VideoLibrary.GetEpisodes", 
                        "params": {"tvshowid": tvshowid, "season": int(season), "properties": ["episode"]}, "id": 1
                    }
                    ep_res = json.loads(xbmc.executeJSONRPC(json.dumps(ep_req)))
                    for ep in ep_res.get('result', {}).get('episodes', []):
                        xbmc.executeJSONRPC(json.dumps({"jsonrpc": "2.0", "method": "VideoLibrary.SetEpisodeDetails", "params": {"episodeid": ep['episodeid'], "playcount": playcount}, "id": 1}))
                        if playcount == 1:
                            xbmc.executeJSONRPC(json.dumps({"jsonrpc": "2.0", "method": "VideoLibrary.SetEpisodeDetails", "params": {"episodeid": ep['episodeid'], "resume": {"position": 0}}, "id": 1}))
                            
                # Cazul 3: Un serial întreg
                elif mediatype in ['tvshow', 'show', 'tv']:
                    tvshowid = found_item['tvshowid']
                    ep_req = {
                        "jsonrpc": "2.0", "method": "VideoLibrary.GetEpisodes", 
                        "params": {"tvshowid": tvshowid, "properties": ["episode"]}, "id": 1
                    }
                    ep_res = json.loads(xbmc.executeJSONRPC(json.dumps(ep_req)))
                    for ep in ep_res.get('result', {}).get('episodes', []):
                        xbmc.executeJSONRPC(json.dumps({"jsonrpc": "2.0", "method": "VideoLibrary.SetEpisodeDetails", "params": {"episodeid": ep['episodeid'], "playcount": playcount}, "id": 1}))
                        if playcount == 1:
                            xbmc.executeJSONRPC(json.dumps({"jsonrpc": "2.0", "method": "VideoLibrary.SetEpisodeDetails", "params": {"episodeid": ep['episodeid'], "resume": {"position": 0}}, "id": 1}))
                            
                # Cazul 4: Film
                elif mediatype in ['movie', 'movies']:
                    target_id = found_item['movieid']
                    xbmc.executeJSONRPC(json.dumps({"jsonrpc": "2.0", "method": "VideoLibrary.SetMovieDetails", "params": {"movieid": target_id, "playcount": playcount}, "id": 1}))
                    if playcount == 1:
                        xbmc.executeJSONRPC(json.dumps({"jsonrpc": "2.0", "method": "VideoLibrary.SetMovieDetails", "params": {"movieid": target_id, "resume": {"position": 0}}, "id": 1}))
                        
            threading.Thread(target=_run_update, daemon=True).start()
        except: pass
    
    def markTrakt(self, params={}):
        from . import trakt
        import json
        get = params.get
        action = get('markTrakt') # 'watched' sau 'unwatched'
        det = unquote(get('detalii'))
        
        try: det = eval(det)
        except: det = {}
        
        mediatype = det.get('mediatype')
        tmdb = det.get('tmdb')
        imdb = det.get('imdb')
        season = det.get('season')
        episode = det.get('episode')
        
        # Payload-ul dinamic în funcție de ce trimitem către Trakt
        payload = {}
        if mediatype == 'movie':
            ids = {}
            if tmdb: ids['tmdb'] = tmdb
            if imdb: ids['imdb'] = imdb
            payload = {"movies": [{"ids": ids}]}
        else: # tvshow, season, episode
            ids = {}
            if tmdb: ids['tmdb'] = tmdb
            if imdb: ids['imdb'] = imdb
            
            show_obj = {"ids": ids}
            if mediatype == 'episode' and season is not None and episode is not None:
                show_obj["seasons"] = [{"number": int(season), "episodes": [{"number": int(episode)}]}]
            elif mediatype == 'season' and season is not None:
                show_obj["seasons"] = [{"number": int(season)}]
                
            payload = {"shows": [show_obj]}
        
        endpoint = '/sync/history' if action == 'watched' else '/sync/history/remove'
        
        try:
            # Trimitem cererea la Trakt
            res = trakt.getTraktAsJson(endpoint, payload, '1')
            
            # --- START FIX KODI LIBRARY ---
            if tmdb:
                self._update_kodi_library_watchstatus(mediatype, action, tmdb, season, episode)
            # --- SFÂRȘIT FIX KODI LIBRARY ---
            
            # Notificare rapidă personalizată
            import xbmcgui
            import os
            mrsp_icon = os.path.join(self.ROOT, 'icon.png')
            
            if action == 'watched':
                msg = "[B]Marcat ca [COLOR cyan]vizionat[/COLOR][/B]"
            else:
                msg = "[B]Marcat ca [COLOR FFFF4444]nevizionat[/COLOR][/B]"
                
            xbmcgui.Dialog().notification("[B][COLOR pink]Trakt[/COLOR][/B]", msg, mrsp_icon, 2500)
        except: pass
            
        # ȘTERGERE CACHE ȘI REFRESH INSTANT
        import xbmcgui
        import xbmc
        win = xbmcgui.Window(10000)
        win.clearProperty('mrsp.trakt.watched.time')
        xbmc.sleep(500) 
        xbmc.executebuiltin("Container.Refresh")
        
    def openTrakt(self, params={}):
        from . import trakt
        import zipfile
        try: 
            from io import BytesIO as StringIO
        except ImportError: 
            from cStringIO import StringIO
        import base64
        import datetime
        import threading
        
        showunreleased = getSettingAsBool('showtraktunreleased')
        new_params = {}
        listings = []
        seelist = []
        action = params.get('openTrakt')
        page = params.get('page')
        page = int(page) if page else 1
        traktCredentials = trakt.getTraktCredentialsInfo()
        items = []
        image = os.path.join(media, 'trakt.png')
        
        # ─── helpers interne ─────────────────────────────────────────
        def _fetch_tmdb_enrich(items_list, content_type):
            """Enrich items: EN for title, RO for artwork/plot."""
            def _enrich_one(it):
                try:
                    m_data = it.get('movie') if 'movie' in it else (it.get('show') if 'show' in it else it)
                    tid = m_data.get('ids', {}).get('tmdb')
                    if tid:
                        url_en = 'https://api.themoviedb.org/3/%s/%s?api_key=%s&language=en-US' % (content_type, tid, tmdb_key())
                        res_en = fetchData(url_en, rtype='json')
                        if res_en: it['tmdb_en'] = res_en
                        url_ro = 'https://api.themoviedb.org/3/%s/%s?api_key=%s&language=ro-RO' % (content_type, tid, tmdb_key())
                        res_ro = fetchData(url_ro, rtype='json')
                        if res_ro: it['tmdb_ro'] = res_ro
                except: pass
            if items_list:
                thrs = [threading.Thread(target=_enrich_one, args=(it,)) for it in items_list]
                for t in thrs: t.start()
                for t in thrs: t.join()
        
        def _get_tmdb_en_title(item):
            en = item.get('tmdb_en', {})
            return en.get('title') or en.get('name') or ''
        
        def _get_tmdb_ro_data(item):
            ro = item.get('tmdb_ro', {})
            en = item.get('tmdb_en', {})
            poster_path = ro.get('poster_path') or en.get('poster_path')
            fanart_path = ro.get('backdrop_path') or en.get('backdrop_path')
            if poster_path and not poster_path.startswith('http'):
                poster_path = 'https://image.tmdb.org/t/p/w500%s' % poster_path
            if fanart_path and not fanart_path.startswith('http'):
                fanart_path = 'https://image.tmdb.org/t/p/w780%s' % fanart_path
            rating = ro.get('vote_average') or en.get('vote_average') or 0.0
            runtime = ro.get('runtime') or en.get('runtime') or 0
            premiered = ro.get('release_date') or ro.get('first_air_date') or en.get('release_date') or en.get('first_air_date') or ''
            plot_v = ro.get('overview') or en.get('overview') or ''
            genres = [g['name'] for g in (ro.get('genres') or en.get('genres') or [])]
            duration = int(runtime) * 60 if runtime else 0
            return poster_path, fanart_path, rating, duration, premiered, plot_v, genres
        
        def _render_trakt_movie(title, display_title, poster_path, fanart_path, rating_v, duration_v, premiered_v, plot_v, tmdb_id, imdb_id):
            """Render a movie item → searchSites."""
            infos = {
                'Title': title, 'Plot': plot_v, 'Rating': float(rating_v),
                'Duration': duration_v, 'Premiered': str(premiered_v),
                'Poster': poster_path or image, 'Fanart': fanart_path or '',
                'mediatype': 'movie', 'tmdb_id': str(tmdb_id) if tmdb_id else '',
                'imdb_id': str(imdb_id) if imdb_id else ''
            }
            np = {'info': str(infos), 'Stype': self.sstype}
            if tmdb_id: np['tmdb_id'] = str(tmdb_id)
            if imdb_id: np['imdb_id'] = str(imdb_id)
            cm = _fav_cm(tmdb_id, title, 'movie', infos)
            if self.context_trakt_search_mode == '0':
                np['modalitate'] = 'edit'; np['query'] = quote(title)
            else:
                np['searchSites'] = 'cuvant'; np['cuvant'] = quote(title)
            listings.append(self.drawItem(title=display_title, action='searchSites', link=np, image=poster_path or image, contextMenu=cm))
        
        def _render_trakt_show(title, display_title, poster_path, fanart_path, rating_v, premiered_v, plot_v, tmdb_id, imdb_id):
            """Render a TV show item → TMDB seasons browser."""
            infos = {
                'Title': title, 'Plot': plot_v, 'Rating': float(rating_v),
                'Premiered': str(premiered_v), 'Poster': poster_path or image, 'Fanart': fanart_path or '',
                'mediatype': 'tvshow', 'tmdb_id': str(tmdb_id) if tmdb_id else '',
                'imdb_id': str(imdb_id) if imdb_id else '', 'TVShowTitle': title
            }
            np = {
                'action_tmdb': 'tv_seasons', 'tmdb_id': str(tmdb_id) if tmdb_id else '',
                'show_title': quote(title), 'poster': quote(poster_path or image),
                'fanart': quote(fanart_path or ''), 'plot': quote(plot_v), 'info': str(infos)
            }
            cm = _fav_cm(tmdb_id, title, 'tv', infos)
            listings.append(self.drawItem(title=display_title, action='openTMDB', link=np, image=poster_path or image, contextMenu=cm))
        
        def _fav_cm(tmdb_id, title, mtype, infos):
            cm = []
            fid = str(tmdb_id) if tmdb_id else ''
            if fid:
                uu = 'tmdb_%s_%s' % (mtype, fid)
                st = 'tmdb_fav_%s' % mtype
                if get_fav(uu):
                    cm.append(('[B][COLOR FFFF69B4]Șterge din TMDB Favorite[/COLOR][/B]',
                        'RunPlugin(%s?action=tmdb_fav&mode=remove&url=%s&title=%s)' % (sys.argv[0], quote(uu), quote(title))))
                else:
                    cm.append(('[B][COLOR FFFF69B4]Adaugă la TMDB Favorite[/COLOR][/B]',
                        'RunPlugin(%s?action=tmdb_fav&mode=add&url=%s&title=%s&site=%s&info=%s)' % (sys.argv[0], quote(uu), quote(title), st, quote(str(infos)))))
            return cm
        
        def _render_tmdb_list_from_results(results, page, trakt_list, is_movie=True):
            """Render a list of TMDb results (from trending/popular/discover endpoints)."""
            tkey = tmdb_key()
            ct = 'movie' if is_movie else 'tv'
            def _dual_fetch(item):
                try:
                    tid = item.get('id')
                    if tid:
                        ue = 'https://api.themoviedb.org/3/%s/%s?api_key=%s&language=en-US' % (ct, tid, tkey)
                        re2 = fetchData(ue, rtype='json')
                        if re2: item['_en'] = re2
                        ur = 'https://api.themoviedb.org/3/%s/%s?api_key=%s&language=ro-RO' % (ct, tid, tkey)
                        rr = fetchData(ur, rtype='json')
                        if rr: item['_ro'] = rr
                except: pass
            thrs = [threading.Thread(target=_dual_fetch, args=(it,)) for it in results]
            for t in thrs: t.start()
            for t in thrs: t.join()
            
            for item in results:
                try:
                    en = item.get('_en', {})
                    ro = item.get('_ro', {})
                    title_en = en.get('title') or en.get('name') or item.get('title') or item.get('name') or ''
                    tmdb_id = item.get('id', '')
                    overview = ro.get('overview') or en.get('overview') or item.get('overview', '') or ''
                    p_path = ro.get('poster_path') or en.get('poster_path') or item.get('poster_path')
                    poster = 'https://image.tmdb.org/t/p/w500%s' % p_path if p_path else image
                    release_date = ro.get('release_date') or ro.get('first_air_date') or en.get('release_date') or en.get('first_air_date') or ''
                    rating = ro.get('vote_average') or en.get('vote_average') or 0.0
                    genres = [g['name'] for g in (ro.get('genres') or en.get('genres') or [])]
                    runtime_min = ro.get('runtime') or en.get('runtime') or 0
                    if not isinstance(runtime_min, int): runtime_min = 0
                    
                    if trakt_list in ('upcoming', 'anticipated'):
                        if not _filter_junk(genres, int(runtime_min)): continue
                    
                    is_up = _is_upcoming(release_date)
                    disp = _fmt_upcoming(title_en, release_date, is_up)
                    
                    if is_movie:
                        _render_trakt_movie(title_en, disp, poster, '', float(rating), int(runtime_min) * 60, release_date, overview, str(tmdb_id), '')
                    else:
                        _render_trakt_show(title_en, disp, poster, '', float(rating), release_date, overview, str(tmdb_id), '')
                except: pass
        
        def _filter_junk(genres_list, runtime_min=0):
            """Return True if item should be kept (not documentary, not short)."""
            if not genres_list: return True
            gl = [g.lower() for g in genres_list]
            if 'documentary' in gl: return False
            if runtime_min and runtime_min < 40: return False
            return True
        
        def _is_upcoming(premiered):
            if not premiered or premiered == '0': return True
            try:
                dc = int(re.sub('[^0-9]', '', str(premiered))[:8])
                tc = int((datetime.datetime.utcnow() - datetime.timedelta(hours=5)).strftime('%Y%m%d'))
                return dc > tc
            except: return False
        
        def _fmt_upcoming(title_str, premiered, upcoming_flag):
            if upcoming_flag:
                r = '[COLOR FFE238EC][B]%s[/B][/COLOR]' % title_str
                if premiered: r += ' [COLOR yellow](%s)[/COLOR]' % premiered
                return r
            return title_str
        
        # ─── autentificare ────────────────────────────────────────────
        if not traktCredentials:
            trakt.authTrakt()
            return
        
        # ═══════════════════════════════════════════════════════════════
        # MENIU PRINCIPAL
        # ═══════════════════════════════════════════════════════════════
        if not action:
            listings.append(self.drawItem(title='[B][COLOR pink]Filme[/COLOR][/B]',
                action='openTrakt', link={'openTrakt': 'filme'}, image=image))
            listings.append(self.drawItem(title='[B][COLOR pink]Seriale[/COLOR][/B]',
                action='openTrakt', link={'openTrakt': 'seriale'}, image=image))
            listings.append(self.drawItem(title='[B][COLOR pink]Liste[/COLOR][/B]',
                action='openTrakt', link={'openTrakt': 'liste'}, image=image))
            xbmcplugin.setContent(int(sys.argv[1]), '')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
        
        # ═══════════════════════════════════════════════════════════════
        # SUB-MENIU FILME
        # ═══════════════════════════════════════════════════════════════
        elif action == 'filme':
            cats = [
                ('Trending Astăzi', 'trending_day'),
                ('Trending Săptămâna asta', 'trending_week'),
                ('Popular', 'popular'),
                ('Premiere', 'premieres'),
                ('În Cinematografe', 'nowplaying'),
                ('Urmează', 'upcoming'),
                ('Anticipate', 'anticipated'),
                ('Top 10 Box Office', 'boxoffice'),
                ('Blockbusters', 'blockbusters'),
                ('În progres', 'in_progress'),
            ]
            for label, key in cats:
                listings.append(self.drawItem(title='[B][COLOR pink]%s[/COLOR][/B]' % label,
                    action='openTrakt', link={'openTrakt': 'movies_content', 'trakt_list': key, 'page': page}, image=image))
            xbmcplugin.setContent(int(sys.argv[1]), '')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
        
        # ═══════════════════════════════════════════════════════════════
        # SUB-MENIU SERIALE
        # ═══════════════════════════════════════════════════════════════
        elif action == 'seriale':
            cats = [
                ('Next Episodes', 'calendar'),
                ('Trending Astăzi', 'trending_day'),
                ('Trending Săptămâna asta', 'trending_week'),
                ('Popular', 'popular'),
                ('Premiere', 'premieres'),
                ('Airing Today', 'airing_today'),
                ('On The Air', 'on_the_air'),
                ('Urmează', 'upcoming'),
                ('Anticipate', 'anticipated'),
                ('Seriale În progres', 'in_progress'),
                ('Episoade În progres', 'episodes_progress'),
            ]
            for label, key in cats:
                lnk = {'openTrakt': 'calendar'} if key == 'calendar' else {'openTrakt': 'shows_content', 'trakt_list': key, 'page': page}
                clr = 'FF33CCFF' if key == 'calendar' else 'pink'
                listings.append(self.drawItem(title='[B][COLOR %s]%s[/COLOR][/B]' % (clr, label),
                    action='openTrakt', link=lnk, image=image))
            xbmcplugin.setContent(int(sys.argv[1]), '')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
        
        # ═══════════════════════════════════════════════════════════════
        # SUB-MENIU LISTE
        # ═══════════════════════════════════════════════════════════════
        elif action == 'liste':
            entries = [
                ('Watchlist', 'watchlist'),
                ('Favorite', 'favorites'),
                ('Listele Mele', 'mylists'),
                ('Seriale Abandonate (Dropped)', 'dropped'),
                ('Istoric', 'history'),
                ('Trending User Lists', 'trending_lists'),
                ('Popular User Lists', 'popular_lists'),
                ('Liked Lists', 'liked_lists'),
                ('Search Lists', 'search_lists'),
            ]
            for label, key in entries:
                lnk = {'openTrakt': key}
                if key in ('trending_lists', 'popular_lists'):
                    lnk['page'] = page
                listings.append(self.drawItem(title='[B][COLOR pink]%s[/COLOR][/B]' % label,
                    action='openTrakt', link=lnk, image=image))
            xbmcplugin.setContent(int(sys.argv[1]), '')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
        
        # ═══════════════════════════════════════════════════════════════
        # SUB-MENIU WATCHLIST / FAVORITE
        # ═══════════════════════════════════════════════════════════════
        elif action in ('watchlist', 'favorites', 'history'):
            prefix = 'watchlist' if action == 'watchlist' else ('favorites' if action == 'favorites' else 'history')
            labels_map = {
                'watchlist': ('Filme (Watchlist)', 'Filme (Favorite)', 'Filme (Istoric)'),
                'favorites': ('Seriale (Watchlist)', 'Seriale (Favorite)', 'Seriale (Istoric)'),
                'history': ('Filme (Istoric)', 'Seriale (Istoric)', ''),
            }
            listings.append(self.drawItem(title='[B][COLOR pink]Filme[/COLOR][/B]',
                action='openTrakt', link={'openTrakt': 'user_content', 'trakt_source': '%s_movies' % prefix, 'page': page}, image=image))
            listings.append(self.drawItem(title='[B][COLOR pink]Seriale[/COLOR][/B]',
                action='openTrakt', link={'openTrakt': 'user_content', 'trakt_source': '%s_shows' % prefix, 'page': page}, image=image))
            xbmcplugin.setContent(int(sys.argv[1]), '')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
        
        # ═══════════════════════════════════════════════════════════════
        # DROPPED SHOWS (redirect to user_content)
        # ═══════════════════════════════════════════════════════════════
        elif action == 'dropped':
            params['openTrakt'] = 'user_content'
            params['trakt_source'] = 'dropped'
            self.openTrakt(params)
            return
        
        # ═══════════════════════════════════════════════════════════════
        # USER LISTS ROUTING (trending_lists, popular_lists, search_lists)
        # ═══════════════════════════════════════════════════════════════
        elif action in ('trending_lists', 'popular_lists', 'search_lists', 'liked_lists'):
            mapping = {'trending_lists': 'trending', 'popular_lists': 'popular', 'search_lists': 'search', 'liked_lists': 'liked'}
            params['openTrakt'] = 'user_lists'
            params['trakt_list_source'] = mapping[action]
            params['page'] = params.get('page', '1')
            self.openTrakt(params)
            return
        
        # ═══════════════════════════════════════════════════════════════
        # CONTINUT FILME (movies_content)
        # ═══════════════════════════════════════════════════════════════
        elif action == 'movies_content':
            trakt_list = params.get('trakt_list', 'popular')
            today_str = datetime.date.today().strftime('%Y-%m-%d')
            endpoint_map = {
                'trending_day': 'trending?limit=30&page=%s',
                'trending_week': 'trending?limit=30&page=%s',
                'popular': 'popular?limit=30&page=%s',
                'premieres': 'premieres?limit=30&page=%s',
                'nowplaying': 'nowplaying?limit=30&page=%s',
                'upcoming': 'upcoming?limit=30&page=%s',
                'anticipated': 'anticipated?limit=30&page=%s',
                'boxoffice': 'boxoffice?limit=30&page=%s',
                'blockbusters': 'popular?limit=30&page=%s',
            }
            
            if trakt_list == 'in_progress':
                # În progres: filme cu resume point din Trakt /sync/playback
                items_data = trakt.getUserPlayback(content_type='movie', page=page, limit=30)
                if items_data:
                    movie_items = []
                    for it in items_data:
                        md = it.get('movie')
                        if md: movie_items.append({'movie': md, 'progress': it.get('progress', 0)})
                    _fetch_tmdb_enrich(movie_items, 'movie')
                    for item in movie_items:
                        md = item.get('movie', {})
                        pct = item.get('progress', 0)
                        poster, fanart, rating_v, duration_v, premiered_v, plot_v, _ = _get_tmdb_ro_data(item)
                        if not poster: poster = image
                        nume = _get_tmdb_en_title(item) or md.get('title', '')
                        pct_tag = ' [COLOR orange]%d%%[/COLOR]' % pct if pct else ''
                        disp = '%s%s' % (nume, pct_tag)
                        _render_trakt_movie(nume, disp, poster, fanart, rating_v, duration_v, premiered_v, plot_v,
                            md.get('ids', {}).get('tmdb'), md.get('ids', {}).get('imdb'))
                    if len(items_data) >= 30:
                        listings.append(self.drawItem(title='[B][COLOR orange]Next >> (%d)[/COLOR][/B]' % (page + 1),
                            action='openTrakt', link={'openTrakt': 'movies_content', 'trakt_list': trakt_list, 'page': page + 1}, image=next_icon))
                xbmcplugin.setContent(int(sys.argv[1]), 'movies')
                xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
                xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
                return
            
            # Blockbusters: folosim TMDb discover sortat dupa venituri
            if trakt_list == 'blockbusters':
                tmdb_ep = 'discover/movie?sort_by=revenue.desc&primary_release_date.lte=%s&vote_count.gte=200' % today_str
                tkey = tmdb_key()
                url = 'https://api.themoviedb.org/3/%s&api_key=%s&language=en-US&page=%s' % (tmdb_ep, tkey, page)
                data = fetchData(url, rtype='json')
                results = data.get('results', []) if data else []
                _render_tmdb_list_from_results(results, page, trakt_list, is_movie=True)
                if data.get('total_pages', 0) > page:
                    listings.append(self.drawItem(title='[B][COLOR orange]Next >> (%d)[/COLOR][/B]' % (page + 1),
                        action='openTrakt', link={'openTrakt': 'movies_content', 'trakt_list': trakt_list, 'page': page + 1}, image=next_icon))
                xbmcplugin.setContent(int(sys.argv[1]), 'movies')
                xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
                xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
                return
            
            # Nowplaying: folosim TMDb pentru filme
            if trakt_list == 'nowplaying':
                tkey = tmdb_key()
                url = 'https://api.themoviedb.org/3/movie/now_playing?api_key=%s&language=en-US&page=%s' % (tkey, page)
                data = fetchData(url, rtype='json')
                results = data.get('results', []) if data else []
                _render_tmdb_list_from_results(results, page, trakt_list, is_movie=True)
                if data.get('total_pages', 0) > page:
                    listings.append(self.drawItem(title='[B][COLOR orange]Next >> (%d)[/COLOR][/B]' % (page + 1),
                        action='openTrakt', link={'openTrakt': 'movies_content', 'trakt_list': trakt_list, 'page': page + 1}, image=next_icon))
                xbmcplugin.setContent(int(sys.argv[1]), 'movies')
                xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
                xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
                return
            
            # Trending day/week, premiere, upcoming, anticipated → TMDb
            tmrw = (datetime.date.today() + datetime.timedelta(days=1)).strftime('%Y-%m-%d')
            max120 = (datetime.date.today() + datetime.timedelta(days=120)).strftime('%Y-%m-%d')
            past60 = (datetime.date.today() - datetime.timedelta(days=60)).strftime('%Y-%m-%d')
            tmdb_movie_map = {
                'trending_day': 'trending/movie/day',
                'trending_week': 'trending/movie/week',
                'premieres': 'discover/movie?sort_by=primary_release_date.desc&primary_release_date.lte=%s&primary_release_date.gte=%s&with_release_type=1|3|2&with_runtime.gte=70&vote_count.gte=5' % (today_str, past60),
                'upcoming': 'discover/movie?sort_by=primary_release_date.asc&primary_release_date.gte=%s&primary_release_date.lte=%s&with_original_language=en&with_runtime.gte=60&without_genres=99&popularity.gte=10&with_release_type=2|3' % (tmrw, max120),
                'anticipated': 'discover/movie?sort_by=popularity.desc&primary_release_date.gte=%s&primary_release_date.lte=%s&with_runtime.gte=60&without_genres=99&popularity.gte=10&with_release_type=2|3' % (tmrw, max120),
            }
            if trakt_list in tmdb_movie_map:
                tmdb_ep = tmdb_movie_map[trakt_list]
                has_qm = '?' in tmdb_ep
                url = 'https://api.themoviedb.org/3/%s%sapi_key=%s&language=en-US&page=%s' % (tmdb_ep, '&' if has_qm else '?', tmdb_key(), page)
                data = fetchData(url, rtype='json')
                results = data.get('results', []) if data else []
                _render_tmdb_list_from_results(results, page, trakt_list, is_movie=True)
                if data and data.get('total_pages', 0) > page:
                    listings.append(self.drawItem(title='[B][COLOR orange]Next >> (%d)[/COLOR][/B]' % (page + 1),
                        action='openTrakt', link={'openTrakt': 'movies_content', 'trakt_list': trakt_list, 'page': page + 1}, image=next_icon))
                xbmcplugin.setContent(int(sys.argv[1]), 'movies')
                xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
                xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
                return
            
            # Fallback: filme din Trakt (popular, boxoffice)
            tkturl = endpoint_map.get(trakt_list, 'popular?limit=30&page=%s') % page
            movielist = trakt.getMovie(tkturl, full=True)
            if not movielist: movielist = []
            
            # Boxoffice are format diferit: [ {movie:..., revenue:...}, ... ]
            if trakt_list == 'boxoffice':
                raw = movielist
                movielist = []
                for it in raw:
                    if 'movie' in it:
                        movielist.append(it)
            
            _fetch_tmdb_enrich(movielist, 'movie')
            
            for item in movielist:
                try:
                    media_data = item.get('movie') if 'movie' in item else item
                    imdb = media_data.get('ids', {}).get('imdb') or ''
                    tmdb = media_data.get('ids', {}).get('tmdb') or ''
                    poster, fanart, rating_v, duration_v, premiered_v, plot_v, genres = _get_tmdb_ro_data(item)
                    if not poster: poster = image
                    nume = _get_tmdb_en_title(item) or media_data.get('title', '')
                    is_up = _is_upcoming(premiered_v)
                    disp = _fmt_upcoming(nume, premiered_v, is_up)
                    _render_trakt_movie(nume, disp, poster, fanart, rating_v, duration_v, premiered_v, plot_v,
                        tmdb, imdb)
                except: pass
            
            if trakt_list != 'boxoffice':
                listings.append(self.drawItem(title='[B][COLOR orange]Next >> (%d)[/COLOR][/B]' % (page + 1),
                    action='openTrakt', link={'openTrakt': 'movies_content', 'trakt_list': trakt_list, 'page': page + 1}, image=next_icon))
            
            xbmcplugin.setContent(int(sys.argv[1]), 'movies')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
        
        # ═══════════════════════════════════════════════════════════════
        # CONTINUT SERIALE (shows_content)
        # ═══════════════════════════════════════════════════════════════
        elif action == 'shows_content':
            trakt_list = params.get('trakt_list', 'popular')
            today_str = datetime.date.today().strftime('%Y-%m-%d')
            
            if trakt_list == 'calendar':
                params['openTrakt'] = 'calendar'
                self.openTrakt(params)
                return
            
            if trakt_list == 'episodes_progress':
                # Episoade în progres: episoade cu resume point din Trakt /sync/playback
                playback_data = trakt.getUserPlayback(page=page, limit=30)
                if playback_data:
                    ep_items = []
                    for it in playback_data:
                        if it.get('type') == 'episode':
                            ep_items.append({
                                'episode': it.get('episode', {}),
                                'show': it.get('show', {}),
                                'progress': it.get('progress', 0)
                            })
                    for it in ep_items:
                        try:
                            ep = it.get('episode', {})
                            sd = it.get('show', {})
                            pct = it.get('progress', 0)
                            show_title = sd.get('title', '') or ep.get('title', '')
                            season = ep.get('season', 0)
                            ep_num = ep.get('number', 0)
                            ep_name = ep.get('title', '')
                            tmdb = sd.get('ids', {}).get('tmdb', '') or ep.get('ids', {}).get('tmdb', '')
                            imdb = sd.get('ids', {}).get('imdb', '') or ep.get('ids', {}).get('imdb', '')
                            poster = image
                            pp = ep.get('images', {}).get('screenshot') or sd.get('poster_path', '')
                            if pp and pp.startswith('/'): poster = 'https://image.tmdb.org/t/p/w500%s' % pp
                            pct_tag = ' [COLOR orange]%d%%[/COLOR]' % pct if pct else ''
                            disp = '%s S%02dE%02d%s' % (show_title, season, ep_num, pct_tag)
                            infos = {
                                'Title': ep_name or disp, 'Plot': ep.get('overview', ''),
                                'Rating': 0, 'Duration': 0, 'Premiered': ep.get('first_aired', ''),
                                'Poster': poster, 'Fanart': '',
                                'mediatype': 'episode', 'tmdb_id': str(tmdb), 'imdb_id': str(imdb),
                                'TVShowTitle': show_title, 'Season': season, 'Episode': ep_num
                            }
                            np = {'info': str(infos), 'Stype': self.sstype, 'tmdb_id': str(tmdb), 'imdb_id': str(imdb)}
                            sq = '%s S%02dE%02d' % (show_title, season, ep_num) if self.context_trakt_search_mode != '2' else '%s S%02d' % (show_title, season)
                            if self.context_trakt_search_mode == '0':
                                np['modalitate'] = 'edit'; np['query'] = quote(sq)
                            else:
                                np['searchSites'] = 'cuvant'; np['cuvant'] = quote(sq)
                            listings.append(self.drawItem(title=disp, action='searchSites', link=np, image=poster))
                        except: pass
                    if len(playback_data) >= 30:
                        listings.append(self.drawItem(title='[B][COLOR orange]Next >> (%d)[/COLOR][/B]' % (page + 1),
                            action='openTrakt', link={'openTrakt': 'shows_content', 'trakt_list': trakt_list, 'page': page + 1}, image=next_icon))
                xbmcplugin.setContent(int(sys.argv[1]), 'tvshows')
                xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
                xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
                return
            
            if trakt_list == 'in_progress':
                # Seriale în progres: seriale cu episoade văzute dar nu complet (ca în TMDb Movies)
                dropped_ids = set()
                try:
                    dropped_raw = trakt.getUserDroppedShows(limit=500)
                    if dropped_raw:
                        for d in dropped_raw:
                            ds = d.get('show', {})
                            did = ds.get('ids', {}).get('trakt') or ds.get('ids', {}).get('tmdb')
                            if did: dropped_ids.add(str(did))
                except: pass
                watched_shows = trakt.syncTVShows()
                if watched_shows:
                    for item in watched_shows:
                        try:
                            sd = item.get('show', {})
                            tvshowtitle = sd.get('title', '')
                            if not tvshowtitle: continue
                            tmdb = sd.get('ids', {}).get('tmdb', '') or ''
                            imdb = sd.get('ids', {}).get('imdb', '') or ''
                            trakt_id = sd.get('ids', {}).get('trakt', '') or ''
                            if str(trakt_id) in dropped_ids or str(tmdb) in dropped_ids: continue
                            watched_eps = sum(len(s.get('episodes', [])) for s in item.get('seasons', []) if s.get('number', 0) > 0)
                            total_eps = int(sd.get('aired_episodes', 0))
                            if total_eps > 0 and 0 < watched_eps < total_eps:
                                if tmdb:
                                    url = 'https://api.themoviedb.org/3/tv/%s?api_key=%s&language=en-US' % (tmdb, tmdb_key())
                                    en_data = fetchData(url, rtype='json')
                                    url_ro = 'https://api.themoviedb.org/3/tv/%s?api_key=%s&language=ro-RO' % (tmdb, tmdb_key())
                                    ro_data = fetchData(url_ro, rtype='json')
                                else:
                                    en_data = None; ro_data = None
                                poster = image
                                if ro_data and ro_data.get('poster_path'):
                                    poster = 'https://image.tmdb.org/t/p/w500%s' % ro_data['poster_path']
                                elif en_data and en_data.get('poster_path'):
                                    poster = 'https://image.tmdb.org/t/p/w500%s' % en_data['poster_path']
                                pct = int(watched_eps * 100 / total_eps)
                                pct_text = '[COLOR orange]%d%%[/COLOR]' % pct if pct else ''
                                disp = '[B]%s[/B] [COLOR yellow](%d/%d)[/COLOR] %s' % (tvshowtitle, watched_eps, total_eps, pct_text)
                                _render_trakt_show(tvshowtitle, disp, poster, '', 0, sd.get('first_aired', ''), sd.get('overview', ''), tmdb, imdb)
                        except: pass
                xbmcplugin.setContent(int(sys.argv[1]), 'tvshows')
                xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
                xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
                return
            
            # TMDb handlers pentru seriale (airing_today, on_the_air, upcoming, trending, premiere, anticipated)
            tmrw = (datetime.date.today() + datetime.timedelta(days=1)).strftime('%Y-%m-%d')
            max31 = (datetime.date.today() + datetime.timedelta(days=31)).strftime('%Y-%m-%d')
            max120 = (datetime.date.today() + datetime.timedelta(days=120)).strftime('%Y-%m-%d')
            past31 = (datetime.date.today() - datetime.timedelta(days=31)).strftime('%Y-%m-%d')
            tmdb_show_map = {
                'airing_today': 'tv/airing_today',
                'on_the_air': 'tv/on_the_air',
                'trending_day': 'trending/tv/day',
                'trending_week': 'trending/tv/week',
                'upcoming': 'discover/tv?sort_by=first_air_date.asc&first_air_date.gte=%s&first_air_date.lte=%s&without_genres=99,10763,10767' % (today_str, max31),
                'premieres': 'discover/tv?sort_by=popularity.desc&first_air_date.gte=%s&first_air_date.lte=%s&without_genres=99,10763,10767' % (past31, today_str),
                'anticipated': 'discover/tv?sort_by=popularity.desc&first_air_date.gte=%s&first_air_date.lte=%s&without_genres=99,10763,10767' % (tmrw, max120),
            }
            
            if trakt_list in tmdb_show_map:
                tmdb_ep = tmdb_show_map[trakt_list]
                tkey = tmdb_key()
                has_qm = '?' in tmdb_ep
                url = 'https://api.themoviedb.org/3/%s%sapi_key=%s&language=en-US&page=%s' % (tmdb_ep, '&' if has_qm else '?', tkey, page)
                data = fetchData(url, rtype='json')
                results = data.get('results', []) if data else []
                _render_tmdb_list_from_results(results, page, trakt_list, is_movie=False)
                if data.get('total_pages', 0) > page:
                    listings.append(self.drawItem(title='[B][COLOR orange]Next >> (%d)[/COLOR][/B]' % (page + 1),
                        action='openTrakt', link={'openTrakt': 'shows_content', 'trakt_list': trakt_list, 'page': page + 1}, image=next_icon))
                xbmcplugin.setContent(int(sys.argv[1]), 'tvshows')
                xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
                xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
                return
            
            # Fallback: seriale din Trakt (popular)
            showlist = trakt.getShowList('popular', page=page, limit=30)
            if not showlist: showlist = []
            
            _fetch_tmdb_enrich(showlist, 'tv')
            
            for item in showlist:
                try:
                    media_data = item.get('show') if 'show' in item else item
                    imdb = media_data.get('ids', {}).get('imdb') or ''
                    tmdb = media_data.get('ids', {}).get('tmdb') or ''
                    poster, fanart, rating_v, _, premiered_v, plot_v, _ = _get_tmdb_ro_data(item)
                    if not poster: poster = image
                    nume = _get_tmdb_en_title(item) or media_data.get('title', '')
                    is_up = _is_upcoming(premiered_v)
                    disp = _fmt_upcoming(nume, premiered_v, is_up)
                    _render_trakt_show(nume, disp, poster, fanart, rating_v, premiered_v, plot_v, tmdb, imdb)
                except: pass
            
            listings.append(self.drawItem(title='[B][COLOR orange]Next >> (%d)[/COLOR][/B]' % (page + 1),
                action='openTrakt', link={'openTrakt': 'shows_content', 'trakt_list': trakt_list, 'page': page + 1}, image=next_icon))
            xbmcplugin.setContent(int(sys.argv[1]), 'tvshows')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
        
        # ═══════════════════════════════════════════════════════════════
        # CONTINUT UTILIZATOR (watchlist, favorites, history, dropped)
        # ═══════════════════════════════════════════════════════════════
        elif action == 'user_content':
            trakt_source = params.get('trakt_source', 'watchlist_movies')
            page = int(params.get('page', '1'))
            is_movie = 'movies' in trakt_source or 'movie' in trakt_source
            ctype = 'movies' if is_movie else 'shows'
            total_items = 0
            
            if trakt_source == 'dropped':
                raw = trakt.getUserDroppedShows(limit=500)
                items_data = []
                if raw:
                    for it in raw:
                        sd = it.get('show')
                        if sd: items_data.append({'show': sd})
            elif trakt_source.startswith('watchlist'):
                raw = trakt.getUserWatchlist(ctype, page=page, limit=30)
                items_data = raw if raw else []
            elif trakt_source.startswith('favorites'):
                raw = trakt.getUserFavorites(ctype, page=page, limit=30)
                items_data = raw if raw else []
            elif trakt_source.startswith('history'):
                items_data = []
                if trakt_source == 'history_shows':
                    _ck = 'mrsp_history_shows_cache'
                    _w = xbmcgui.Window(10000)
                    _cached = _w.getProperty(_ck)
                    if _cached:
                        items_data = json.loads(_cached)
                    else:
                        seen = {}
                        for api_page in range(1, 21):
                            raw = trakt.getUserHistory(ctype, page=api_page, limit=100)
                            if not raw or len(raw) == 0: break
                            for item in raw:
                                sd = item.get('show', {})
                                sid = sd.get('ids', {}).get('tmdb')
                                if sid:
                                    if sid not in seen:
                                        seen[sid] = True
                                        items_data.append(item)
                                else:
                                    items_data.append(item)
                        _w.setProperty(_ck, json.dumps(items_data))
                    total_items = len(items_data)
                    start = (page - 1) * 20
                    end = start + 20
                    items_data = items_data[start:end]
                else:
                    raw = trakt.getUserHistory(ctype, page=page, limit=30)
                    items_data = raw if raw else []
            else:
                items_data = []
            
            if not items_data:
                xbmcplugin.setContent(int(sys.argv[1]), 'movies' if is_movie else 'tvshows')
                xbmcplugin.addDirectoryItems(int(sys.argv[1]), [], len(listings))
                xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
                return
            
            ct = 'movie' if is_movie else 'tv'
            _fetch_tmdb_enrich(items_data, ct)
            
            for item in items_data:
                try:
                    md = item.get('movie') if is_movie else item.get('show')
                    if not md: continue
                    ids = md.get('ids', {})
                    imdb = ids.get('imdb') or ''
                    tmdb = ids.get('tmdb') or ''
                    poster, fanart, rating_v, duration_v, premiered_v, plot_v, _ = _get_tmdb_ro_data(item)
                    if not poster: poster = image
                    nume = _get_tmdb_en_title(item) or md.get('title', '')
                    is_up = _is_upcoming(premiered_v)
                    disp = _fmt_upcoming(nume, premiered_v, is_up)
                    if is_movie:
                        _render_trakt_movie(nume, disp, poster, fanart, rating_v, duration_v, premiered_v, plot_v, tmdb, imdb)
                    else:
                        _render_trakt_show(nume, disp, poster, fanart, rating_v, premiered_v, plot_v, tmdb, imdb)
                except: pass
            
            page_limit = 20 if trakt_source == 'history_shows' else 30
            if (trakt_source == 'history_shows' and page * 20 < total_items) or (trakt_source != 'history_shows' and len(items_data) >= page_limit):
                listings.append(self.drawItem(title='[B][COLOR orange]Next >> (%d)[/COLOR][/B]' % (page + 1),
                    action='openTrakt', link={'openTrakt': 'user_content', 'trakt_source': trakt_source, 'page': page + 1}, image=next_icon))
            
            xbmcplugin.setContent(int(sys.argv[1]), 'movies' if is_movie else 'tvshows')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
        
        # ═══════════════════════════════════════════════════════════════
        # LISTE COMUNITATE (trending_lists, popular_lists, search_lists)
        # ═══════════════════════════════════════════════════════════════
        elif action == 'user_lists':
            list_source = params.get('trakt_list_source', 'trending')
            page = int(params.get('page', '1'))
            query = params.get('trakt_query', '')
            
            if list_source == 'search':
                # Cache trick pentru back navigation
                win_cache = xbmcgui.Window(10000)
                cache_key = 'mrsp_trakt_search_lists'
                container_path = xbmc.getInfoLabel('Container.FolderPath')
                cached_query = win_cache.getProperty(cache_key)
                is_refresh = cached_query and ('openTrakt=user_lists' in container_path) and ('trakt_list_source=search' in container_path) and ('trakt_query=' not in container_path)
                
                if is_refresh:
                    query = cached_query
                else:
                    if not query:
                        dialog = xbmcgui.Dialog()
                        query = dialog.input('Caută liste Trakt:', type=xbmcgui.INPUT_ALPHANUM)
                        if query:
                            win_cache.setProperty(cache_key, query)
                        else:
                            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=False)
                            return
                    else:
                        win_cache.setProperty(cache_key, query)
                
                if not query:
                    xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=False)
                    return
                
                lists_data = trakt.searchTraktLists(query, page=page, limit=30)
                if lists_data:
                    lists_data = [item.get('list', item) for item in lists_data if isinstance(item, dict)]
                else:
                    xbmcgui.Dialog().notification("[B][COLOR pink]Trakt[/COLOR][/B]", "Niciun rezultat pentru: %s" % query, image, 3000, False)
            else:
                if list_source == 'trending':
                    lists_data = trakt.getTrendingLists(page=page, limit=30)
                elif list_source == 'popular':
                    lists_data = trakt.getPopularLists(page=page, limit=30)
                elif list_source == 'liked':
                    raw = trakt.getLikedLists(page=page, limit=30)
                    if raw:
                        lists_data = [item.get('list', item) for item in raw if isinstance(item, dict)]
                    else:
                        lists_data = None
                else:
                    lists_data = None
            
            if lists_data:
                for item in lists_data:
                    try:
                        lst = item.get('list', item)
                        list_name = lst.get('name', 'Unknown List')
                        user_name = lst.get('user', {}).get('username', 'unknown')
                        item_count = lst.get('item_count', 0)
                        list_id = lst.get('ids', {}).get('slug') or str(lst.get('ids', {}).get('trakt', ''))
                        likes = lst.get('likes', 0)
                        description = lst.get('description', '')
                        plot_text = description or '%s — %d iteme, %d likes, de %s' % (list_name, item_count, likes, user_name)
                        
                        if list_id:
                            title_disp = '[B]%s[/B] [COLOR gray]de %s (%d iteme, %d likes)[/COLOR]' % (list_name, user_name, item_count, likes)
                            listings.append(self.drawItem(title=title_disp,
                                action='openTrakt',
                                link={'openTrakt': 'community_list_items', 'list_user': user_name, 'list_slug': list_id, 'page': '1',
                                      'info': {'Title': list_name, 'Plot': plot_text, 'mediatype': 'movie'}},
                                image=image))
                    except: pass
                
                if len(lists_data) >= 30:
                    next_link = {'openTrakt': 'user_lists', 'trakt_list_source': list_source, 'page': page + 1}
                    if query: next_link['trakt_query'] = query
                    listings.append(self.drawItem(title='[B][COLOR orange]Next >> (%d)[/COLOR][/B]' % (page + 1),
                        action='openTrakt', link=next_link, image=next_icon))
            
            xbmcplugin.setContent(int(sys.argv[1]), '')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
        
        # ═══════════════════════════════════════════════════════════════
        # ITEMI DINTR-O LISTA COMUNITATE
        # ═══════════════════════════════════════════════════════════════
        elif action == 'community_list_items':
            list_user = params.get('list_user', '')
            list_slug = params.get('list_slug', '')
            page = int(params.get('page', '1'))
            items_data = trakt.getListItems(list_user, list_slug, page=page, limit=30)
            
            def _enrich_list_item(item):
                try:
                    i_type = item.get('type')
                    media_item = item.get(i_type)
                    if i_type == 'episode':
                        tid = item.get('show', {}).get('ids', {}).get('tmdb')
                    else:
                        tid = media_item.get('ids', {}).get('tmdb') if media_item else None
                    if tid:
                        tm_type = 'movie' if i_type == 'movie' else 'tv'
                        ue = 'https://api.themoviedb.org/3/%s/%s?api_key=%s&language=en-US' % (tm_type, tid, tmdb_key())
                        re2 = fetchData(ue, rtype='json')
                        if re2: item['_en'] = re2
                        ur = 'https://api.themoviedb.org/3/%s/%s?api_key=%s&language=ro-RO' % (tm_type, tid, tmdb_key())
                        rr = fetchData(ur, rtype='json')
                        if rr: item['_ro'] = rr
                except: pass
            
            if items_data:
                thrs = [threading.Thread(target=_enrich_list_item, args=(it,)) for it in items_data]
                for t in thrs: t.start()
                for t in thrs: t.join()
                
                for item in items_data:
                    try:
                        item_type = item.get('type')
                        media_item = item.get(item_type)
                        if not media_item: continue
                        ids = media_item.get('ids', {})
                        imdb = ids.get('imdb', '')
                        tmdb = ids.get('tmdb', '')
                        show_imdb, show_tmdb = imdb, tmdb
                        if item_type == 'episode':
                            sd = item.get('show', {})
                            si = sd.get('ids', {})
                            show_imdb = si.get('imdb', '') or imdb
                            show_tmdb = si.get('tmdb', '') or tmdb
                        
                        en = item.get('_en', {})
                        ro = item.get('_ro', {})
                        title_en = en.get('title') or en.get('name') or media_item.get('title', '')
                        poster = image
                        if ro.get('poster_path') or en.get('poster_path'):
                            pp = ro.get('poster_path') or en.get('poster_path') or ''
                            poster = 'https://image.tmdb.org/t/p/w500%s' % pp
                        rating_v = ro.get('vote_average') or en.get('vote_average') or 0.0
                        premiered_v = ro.get('release_date') or ro.get('first_air_date') or en.get('release_date') or en.get('first_air_date') or ''
                        plot_v = ro.get('overview') or en.get('overview') or media_item.get('overview', '') or ''
                        duration_v = en.get('runtime', 0) or 0
                        if not isinstance(duration_v, int): duration_v = 0
                        duration_v = int(duration_v) * 60 if duration_v else 0
                        
                        if item_type == 'episode':
                            show_title = item.get('show', {}).get('title', '')
                            season = media_item.get('season')
                            episode = media_item.get('number')
                            display_name = '%s - S%02dE%02d - %s' % (show_title, season, episode, media_item.get('title', ''))
                            search_query = '%s S%02dE%02d' % (show_title, season, episode) if self.context_trakt_search_mode != '2' else '%s S%02d' % (show_title, season)
                            infos = {
                                'Title': media_item.get('title', ''), 'Plot': plot_v, 'Rating': float(rating_v),
                                'Duration': duration_v, 'Premiered': str(premiered_v),
                                'Poster': poster, 'mediatype': 'episode',
                                'tmdb_id': str(show_tmdb or tmdb), 'imdb_id': str(show_imdb or imdb),
                                'TVShowTitle': show_title, 'Season': season, 'Episode': episode
                            }
                            np = {'info': str(infos), 'Stype': self.sstype}
                            if show_tmdb or tmdb: np['tmdb_id'] = str(show_tmdb or tmdb)
                            if show_imdb or imdb: np['imdb_id'] = str(show_imdb or imdb)
                            if self.context_trakt_search_mode == '0':
                                np['modalitate'] = 'edit'; np['query'] = quote(search_query)
                            else:
                                np['searchSites'] = 'cuvant'; np['cuvant'] = quote(search_query)
                            listings.append(self.drawItem(title=display_name, action='searchSites', link=np, image=poster))
                        elif item_type == 'movie':
                            is_up = _is_upcoming(premiered_v)
                            disp = _fmt_upcoming(title_en, premiered_v, is_up)
                            _render_trakt_movie(title_en, disp, poster, '', rating_v, duration_v, premiered_v, plot_v, str(tmdb), str(imdb))
                        elif item_type == 'show':
                            is_up = _is_upcoming(premiered_v)
                            disp = _fmt_upcoming(title_en, premiered_v, is_up)
                            _render_trakt_show(title_en, disp, poster, '', rating_v, premiered_v, plot_v, str(tmdb), str(imdb))
                    except: pass
                
                if len(items_data) >= 30:
                    listings.append(self.drawItem(title='[B][COLOR orange]Next >> (%d)[/COLOR][/B]' % (page + 1),
                        action='openTrakt', link={'openTrakt': 'community_list_items', 'list_user': list_user, 'list_slug': list_slug, 'page': page + 1}, image=next_icon))
            
            xbmcplugin.setContent(int(sys.argv[1]), 'movies')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
        
        # ═══════════════════════════════════════════════════════════════
        # LISTELE MELE (mylists) + listitems (pastrate din codul vechi)
        # ═══════════════════════════════════════════════════════════════
        elif action == 'mylists':
            my_username = __settings__.getSetting('trakt.username')
            if not my_username:
                xbmcgui.Dialog().ok("Utilizator Trakt Lipsa", "Te rugam sa introduci numele de utilizator Trakt in setarile addon-ului.")
            else:
                my_lists = trakt.getUserLists(my_username)
                if my_lists:
                    for a_list in my_lists:
                        list_name = a_list.get('name')
                        list_id = a_list.get('ids', {}).get('slug')
                        item_count = a_list.get('item_count', 0)
                        description = a_list.get('description', '')
                        plot_text = description or 'Lista mea: %s (%d iteme)' % (list_name, item_count)
                        if list_name and list_id:
                            listings.append(self.drawItem(
                                title = '[B]%s[/B] [COLOR gray](%d iteme)[/COLOR]' % (list_name, item_count),
                                action = 'openTrakt',
                                link = {'openTrakt': 'community_list_items', 'list_user': my_username, 'list_slug': list_id, 'page': '1',
                                      'info': {'Title': list_name, 'Plot': plot_text, 'mediatype': 'movie'}},
                                image = image
                            ))
            xbmcplugin.setContent(int(sys.argv[1]), '')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
        
        # ═══════════════════════════════════════════════════════════════
        # CALENDAR / NEXT EPISODES (pastrat integral din codul original)
        # ═══════════════════════════════════════════════════════════════
        elif action == 'calendar':
            # ══════════════════════════════════════════════════════════
            # ADĂUGAT: Preluăm serialele ascunse din calendarul Trakt
            # Endpoint: /users/hidden/calendar?type=show
            # (serialele pe care le-ai dat "Hide from Calendar" pe trakt.tv)
            # ══════════════════════════════════════════════════════════
            hidden_tvdb_ids = set()
            hidden_imdb_ids = set()
            try:
                hidden_cal = trakt.getTraktAsJson('/users/hidden/calendar?type=show&limit=500') or []
                hidden_prog = trakt.getTraktAsJson('/users/hidden/progress_watched?type=show&limit=500') or []
                hidden_drop = trakt.getTraktAsJson('/users/hidden/dropped?type=show&limit=500') or []
                for h in hidden_cal + hidden_prog + hidden_drop:
                    h_ids = h.get('show', {}).get('ids', {})
                    if h_ids.get('tvdb'):
                        hidden_tvdb_ids.add(re.sub('[^0-9]', '', str(h_ids['tvdb'])))
                    if h_ids.get('imdb'):
                        hidden_imdb_ids.add(str(h_ids['imdb']))
                log("### [Trakt Calendar]: %d seriale ascunse sau dropped filtrate." % len(hidden_tvdb_ids))
            except Exception as e:
                log("### [Trakt Calendar]: Eroare la preluarea hidden: %s" % str(e))
            # ══════════════════════════════════════════════════════════
            syncs = trakt.syncTVShows()
            if syncs:
                for item in syncs:
                    try:
                        num_1 = 0
                        for i in range(0, len(item['seasons'])):
                            if item['seasons'][i]['number'] > 0:
                                num_1 += len(item['seasons'][i]['episodes'])
                        num_2 = int(item['show']['aired_episodes'])

                        # === START MODIFICARE: PERMITEM VERIFICAREA EPISOADELOR NELANSATE ===
                        if num_1 >= num_2:
                            # Dacă utilizatorul a văzut tot ce a apărut, verificăm statusul serialului
                            status = item.get('show', {}).get('status', '').lower()
                            # Dacă serialul s-a terminat sau e anulat, clar nu mai apare nimic nou (dăm skip)
                            if status in ['ended', 'canceled']:
                                continue
                            # Dacă serialul e activ (returning series), îl lăsăm să treacă pentru a prinde 
                            # episodul din următoarele 7 zile.
                        # === SFÂRȘIT MODIFICARE ===

                        tvshowtitle = item['show']['title']
                        if not tvshowtitle:
                            raise Exception()
                        tvshowtitle = replaceHTMLCodes(tvshowtitle)

                        year = item['show']['year']
                        year = re.sub('[^0-9]', '', str(year))
                        if int(year) > int((datetime.datetime.utcnow() - datetime.timedelta(hours=5)).strftime('%Y')):
                            raise Exception()

                        imdb = item['show']['ids']['imdb']
                        if imdb is None or imdb == '':
                            imdb = '0'

                        tvdb = item['show']['ids']['tvdb']
                        if tvdb is None or tvdb == '':
                            raise Exception()
                        tvdb = re.sub('[^0-9]', '', str(tvdb))

                        if str(tvdb) in hidden_tvdb_ids:
                            continue
                        if imdb and imdb != '0' and str(imdb) in hidden_imdb_ids:
                            continue

                        try:
                            tmdb = item['show']['ids'].get('tmdb')
                            if tmdb is None:
                                tmdb = ''
                        except:
                            tmdb = ''

                        # ID-ul Trakt (necesar pentru progress endpoint)
                        trakt_id = item['show']['ids'].get('trakt', '')
                        trakt_slug = item['show']['ids'].get('slug', '')

                        last_watched = item['last_watched_at']
                        if last_watched is None or last_watched == '':
                            last_watched = '0'

                        items.append({
                            'imdb': imdb, 'tvdb': tvdb, 'tmdb': tmdb,
                            'trakt_id': trakt_id, 'trakt_slug': trakt_slug,
                            'tvshowtitle': tvshowtitle, 'year': year,
                            '_last_watched': last_watched
                        })
                    except:
                        pass

                def items_list(i, seelist):
                    try:
                        # ══════════════════════════════════════════════
                        # ÎNLOCUIT TVDB cu Trakt progress API
                        # Trakt ne spune direct următorul episod!
                        # ══════════════════════════════════════════════
                        show_id = i.get('trakt_id') or i.get('trakt_slug') or i.get('imdb')
                        if not show_id:
                            return

                        progress = trakt.getTraktAsJson(
                            '/shows/%s/progress/watched?specials=false&count_specials=false' % show_id
                        )
                        if not progress:
                            return

                        next_ep = progress.get('next_episode')
                        if not next_ep:
                            # Nu există episod următor = complet vizionat
                            return

                        season = '%02d' % int(next_ep.get('season', 0))
                        episode = '%02d' % int(next_ep.get('number', 0))

                        if int(season) == 0:
                            return  # Skip speciale

                        title = next_ep.get('title', '')
                        if title:
                            title = replaceHTMLCodes(title)
                        else:
                            title = 'Episode %s' % episode

                        tvshowtitle = i['tvshowtitle']
                        imdb = i['imdb']
                        tvdb = i['tvdb']
                        tmdb = i.get('tmdb', '')
                        year = i['year']

                        # ══════════════════════════════════════════════
                        # Determinăm dacă e lansat sau nu
                        # ══════════════════════════════════════════════
                        premiered = '0'
                        unaired = ''
                        status = ''

                        # Obținem detalii show pentru status
                        try:
                            show_data = progress.get('show', {})
                            # Dacă progress nu are show, luăm din alt loc
                        except:
                            pass

                        # ══════════════════════════════════════════════
                        # Îmbogățim cu TMDb (poster, plot, dată, durată)
                        # ══════════════════════════════════════════════
                        poster = ''
                        plot = ''
                        duration_v = 0
                        rating_v = 0.0
                        premiered_v = premiered
                        studio = ''
                        genre = ''
                        left_eps = 0  # <--- LINIA INSERATĂ
                        votes = ''
                        director = ''
                        writer = ''
                        cast = []

                        try:
                            tmdb_id = i.get('tmdb')
                            if tmdb_id:
                                api_key = tmdb_key()

                                # Detalii episod TMDb
                                url_tmdb = 'https://api.themoviedb.org/3/tv/%s/season/%s/episode/%s?api_key=%s&language=ro-RO' % (
                                    tmdb_id, int(season), int(episode), api_key
                                )
                                tm_d = fetchData(url_tmdb, rtype='json')
                                if not tm_d or not tm_d.get('overview'):
                                    url_tmdb = url_tmdb.replace('ro-RO', 'en-US')
                                    tm_d = fetchData(url_tmdb, rtype='json')

                                if tm_d:
                                    rating_v = tm_d.get('vote_average', 0.0)
                                    r_time = tm_d.get('runtime', 0)
                                    duration_v = int(r_time) * 60 if r_time else 0
                                    if tm_d.get('overview'):
                                        plot = tm_d['overview']
                                    if tm_d.get('name'):
                                        title = tm_d['name']
                                    if tm_d.get('air_date'):
                                        premiered_v = tm_d['air_date']
                                    if tm_d.get('still_path'):
                                        poster = 'https://image.tmdb.org/t/p/w500%s' % tm_d['still_path']

                                # Detalii show TMDb (pentru studio, gen)
                                url_show = 'https://api.themoviedb.org/3/tv/%s?api_key=%s&language=ro-RO' % (
                                    tmdb_id, api_key
                                )
                                tm_show = fetchData(url_show, rtype='json')
                                if tm_show:
                                    if tm_show.get('networks'):
                                        studio = tm_show['networks'][0].get('name', '')
                                    if tm_show.get('genres'):
                                        genre = ' / '.join([g['name'] for g in tm_show['genres']])
                                    if tm_show.get('status'):
                                        status = tm_show['status']
                                    
                                    # --- COD INSERAT START ---
                                    for s_info in tm_show.get('seasons', []):
                                        if s_info.get('season_number') == int(season):
                                            t_eps = s_info.get('episode_count', 0)
                                            if t_eps >= int(episode): left_eps = t_eps - int(episode) + 1
                                            break
                                    # --- COD INSERAT END ---
                                    
                                    # Poster show ca fallback
                                    if not poster and tm_show.get('poster_path'):
                                        poster = 'https://image.tmdb.org/t/p/w500%s' % tm_show['poster_path']
                        except:
                            pass

                        # --- COD INSERAT START ---
                        if left_eps == 0 and progress.get('seasons'):
                            for s_info in progress['seasons']:
                                if s_info.get('number') == int(season):
                                    t_eps = s_info.get('aired', 0)
                                    if t_eps >= int(episode): left_eps = t_eps - int(episode) + 1
                                    break
                        # --- COD INSERAT END ---

                        # Fallback pe data din Trakt dacă TMDb n-a dat
                        if premiered_v == '0' or not premiered_v:
                            try:
                                # Trakt episode are first_aired
                                trakt_ep_url = '/shows/%s/seasons/%s/episodes/%s?extended=full' % (
                                    show_id, int(season), int(episode)
                                )
                                trakt_ep = trakt.getTraktAsJson(trakt_ep_url)
                                if trakt_ep and trakt_ep.get('first_aired'):
                                    premiered_v = trakt_ep['first_aired'][:10]
                                    if trakt_ep.get('overview') and not plot:
                                        plot = trakt_ep['overview']
                                    if trakt_ep.get('title') and title == ('Episode %s' % episode):
                                        title = trakt_ep['title']
                                    if trakt_ep.get('rating'):
                                        rating_v = rating_v or trakt_ep['rating']
                                    if trakt_ep.get('runtime') and not duration_v:
                                        duration_v = int(trakt_ep['runtime']) * 60
                            except:
                                pass

                        # === START MODIFICARE: LOGICA 7 ZILE ===
                        hide_episode = False
                        days_left = 0
                        unaired = False

                        try:
                            if premiered_v and premiered_v != '0':
                                # Folosim Regex pentru a extrage garantat Anul, Luna și Ziua
                                m_date = re.search(r'(\d{4})[-\.]?(\d{2})[-\.]?(\d{2})', str(premiered_v))
                                if m_date:
                                    import datetime
                                    air_date = datetime.date(int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3)))
                                    today_date = (datetime.datetime.utcnow() - datetime.timedelta(hours=5)).date()
                                    days_left = (air_date - today_date).days
                                    
                                    if days_left > 0:
                                        unaired = True
                                        # Ascunde dacă sunt mai mult de 7 zile
                                        if days_left > 7:
                                            hide_episode = True
                                    else:
                                        unaired = False
                                else:
                                    unaired = False
                            else:
                                unaired = True
                                hide_episode = True
                        except:
                            # Dacă dă orice eroare de calcul, le lăsăm albe/verzi (lansate)
                            unaired = False
                        # === SFARSIT MODIFICARE ===

                        # Curățare plot
                        if plot:
                            try:
                                plot = unquote(str(plot)).replace('%2C', ',').replace('%3A', ':').replace('%27', "'")
                            except:
                                pass

                        title = replaceHTMLCodes(title)

                        # Dacă e apelat din 'episodes_progress' (fără hide), forțăm hide_episode=False
                        if params.get('_no_hide') == 'true':
                            hide_episode = False

                        seelist.append({
                            'imdb': imdb, 'tvdb': tvdb, 'tmdb': tmdb,
                            'tvshowtitle': tvshowtitle, 'year': year,
                            'snum': season, 'enum': episode,
                            'premiered': premiered_v, 'unaired': unaired,
                            'hide_episode': hide_episode, 'days_left': days_left,
                            '_last_watched': i.get('_last_watched', '0'),
                            'left_eps': left_eps, # <--- LINIA INSERATĂ
                            'info': {
                                'Title': title,
                                'Season': int(season),
                                'Episode': int(episode),
                                'TVShowTitle': tvshowtitle,
                                'Year': year,
                                'Premiered': premiered_v,
                                'Status': status,
                                'Studio': studio,
                                'Genre': genre,
                                'Rating': float(rating_v) if rating_v else 0.0,
                                'Duration': duration_v,
                                'Votes': votes,
                                'Director': director,
                                'Writer': writer,
                                'Cast': cast,
                                'Plot': plot,
                                'imdb': imdb, 'tvdb': tvdb,
                                'tmdb_id': str(tmdb) if tmdb else '',
                                'imdb_id': str(imdb) if imdb else '',
                                'Poster': poster
                            }
                        })
                    except:
                        pass

            threads = []
            for i in items:
                threads.append(threading.Thread(
                    name=i.get('tvshowtitle'),
                    target=items_list,
                    args=(i, seelist,)
                ))
            get_threads(threads, 'Deschidere', 0)
            # Sortare: întâi episoadele lansate (ordonate după ultima vizionare), apoi cele nelansate la coadă
            aired = [s for s in seelist if not s.get('unaired', False)]
            unaired = [s for s in seelist if s.get('unaired', False)]
            aired.sort(key=lambda k: str(k.get('_last_watched', '0')), reverse=True)
            unaired.sort(key=lambda k: str(k.get('_last_watched', '0')), reverse=True)
            seelist = aired + unaired
            
            for show in seelist:
                cm = []
                _cal_show = show.get('tvshowtitle', '')
                _cal_snum = show.get('snum', '00')
                _cal_enum = show.get('enum', '00')
                _cal_ep_title = show.get('info', {}).get('Title', '')
                _cal_premiered = show.get('premiered', '')
                
                _cal_ep_code = 'S%sE%s' % (_cal_snum, _cal_enum)
                
                # Logica pentru status episod (Premieră, Final, rămase)
                ep_num = int(_cal_enum)
                left_eps = show.get('left_eps', 0)
                
                status_text = ''
                if ep_num == 1:
                    status_text = '  [B][COLOR FF00FA9A]• Premieră[/COLOR][/B]'
                elif left_eps == 1:
                    status_text = '  [B][COLOR FFFF4444]• Final[/COLOR][/B]'
                elif left_eps > 1:
                    status_text = ' [B][COLOR orange] (%d)[/COLOR][/B]' % left_eps

                # ══════════════════════════════════════════════════════
                # FIX: Construim numele afișat CU serialul inclus
                # Format: Serial - S01E01 - Nume Episod  • Premieră
                # ══════════════════════════════════════════════════════
                if show.get('unaired'):
                    # Nelansate: totul roșu + status + data în galben
                    nume_afisare = '[B][COLOR FFE238EC]%s[/COLOR][/B] - [B][COLOR FFE238EC]%s[/COLOR][/B]' % (_cal_show, _cal_ep_code)
                    if _cal_ep_title and _cal_ep_title != '0':
                        nume_afisare += ' - [I][B][COLOR FFE238EC]%s[/COLOR][/B][/I]' % _cal_ep_title
                    
                    nume_afisare += status_text
                    
                    # === TEXT INTELIGENT 7 ZILE ===
                    days_left = show.get('days_left', 0)
                    if days_left == 1:
                        nume_afisare += '  [B][COLOR yellow](mâine)[/COLOR][/B]'
                    elif days_left == 2:
                        nume_afisare += '  [B][COLOR yellow](poimâine)[/COLOR][/B]'
                    elif days_left > 2:
                        nume_afisare += '  [B][COLOR yellow](în %d zile)[/COLOR][/B]' % days_left
                    elif _cal_premiered and _cal_premiered != '0':
                        nume_afisare += '  [B][COLOR yellow](%s)[/COLOR][/B]' % _cal_premiered
                else:
                    # Lansate: serial verde, episod alb, titlu personalizat FFCCCCFF
                    nume_afisare = '[B][COLOR FF6AFB92]%s[/COLOR][/B] - [B][COLOR FFFFFFFF]%s[/COLOR][/B]' % (_cal_show, _cal_ep_code)
                    if _cal_ep_title and _cal_ep_title != '0':
                        nume_afisare += ' - [B][I][COLOR FFCCCCFF]%s[/COLOR][/I][/B]' % _cal_ep_title
                        
                    nume_afisare += status_text
                
                titluc = show.get('tvshowtitle')
                sezon = int(show.get('snum'))
                episod = int(show.get('enum'))
                
                search_query = ""
                if self.context_trakt_search_mode == '2':
                     search_query = '%s S%02d' % (titluc, sezon)
                else:
                     search_query = '%s S%02dE%02d' % (titluc, sezon, episod)
                
                cm.append(('Caută Variante', 'Container.Update(%s?action=searchSites&modalitate=edit&query=%s&Stype=%s)' % (sys.argv[0], quote(search_query), self.sstype)))
                
                # === ADĂUGARE BROWSE SEASON & SHOW ===
                _tmdb_id = show.get('tmdb')
                if _tmdb_id:
                    _poster_enc = quote(str(show.get('info', {}).get('Poster', '')))
                    _fanart_enc = quote(str(show.get('info', {}).get('Fanart', '')))
                    _plot_enc = quote(str(show.get('info', {}).get('Plot', '')))
                    _rating = str(show.get('info', {}).get('Rating', ''))
                    
                    cm.append(('[B][COLOR FF00CED1]Browse Season %s[/COLOR][/B]' % sezon, 'Container.Update(%s?action=openTMDB&action_tmdb=tv_episodes&tmdb_id=%s&season=%s&show_title=%s&poster=%s&fanart=%s&plot=%s&rating=%s)' % (
                        sys.argv[0], _tmdb_id, sezon, quote(titluc), _poster_enc, _fanart_enc, _plot_enc, _rating)))
                        
                    cm.append(('[B][COLOR FF00CED1]Browse Show[/COLOR][/B]', 'Container.Update(%s?action=openTMDB&action_tmdb=tv_seasons&tmdb_id=%s&show_title=%s&poster=%s&fanart=%s&plot=%s&rating=%s)' % (
                        sys.argv[0], _tmdb_id, quote(titluc), _poster_enc, _fanart_enc, _plot_enc, _rating)))
                # =====================================
                
                # ══════════════════════════════════════════════════════
                # FIX PRINCIPAL: Copiem info-ul și punem Title complet
                # Astfel drawItem va afișa numele formatat, nu doar
                # numele episodului
                # ══════════════════════════════════════════════════════
                info_copy = dict(show.get('info', {}))
                info_copy['Title'] = nume_afisare
                
                new_params = {}
                new_params['info'] = str(info_copy)
                new_params['Stype'] = self.sstype
                
                # =====================================================
                # FIX: Adăugăm ID-urile și EPISODUL direct în parametri
                # =====================================================
                if show.get('tmdb'):
                    new_params['tmdb_id'] = str(show.get('tmdb'))
                if show.get('imdb') and show.get('imdb') != '0':
                    new_params['imdb_id'] = str(show.get('imdb'))
                    
                new_params['season'] = str(sezon)
                new_params['episode'] = str(episod)
                new_params['showname'] = quote(titluc)
                # =====================================================
                
                if self.context_trakt_search_mode == '0':
                    new_params['modalitate'] = 'edit'
                    new_params['query'] = quote(search_query)
                else:
                    new_params['searchSites'] = 'cuvant'
                    new_params['cuvant'] = quote(search_query)

                # Ascunde strict episoadele peste 7 zile sau fără dată.
                # Episoadele lansate sau care apar în maxim 7 zile vor fi afișate mereu.
                if show.get('hide_episode'):
                    continue
                    
                fav_tmdb_id = show.get('tmdb')
                if fav_tmdb_id:
                    m_type_force = 'tv'
                    site_type = 'tmdb_fav_%s' % m_type_force
                    unique_url = 'tmdb_%s_%s' % (m_type_force, fav_tmdb_id)
                    if get_fav(unique_url):
                        cm.append(('[B][COLOR FFFF69B4]Șterge din TMDB Favorite[/COLOR][/B]', 'RunPlugin(%s?action=tmdb_fav&mode=remove&url=%s&title=%s)' % (sys.argv[0], quote(unique_url), quote(titluc))))
                    else:
                        cm.append(('[B][COLOR FFFF69B4]Adaugă la TMDB Favorite[/COLOR][/B]', 'RunPlugin(%s?action=tmdb_fav&mode=add&url=%s&title=%s&site=%s&info=%s)' % (sys.argv[0], quote(unique_url), quote(titluc), site_type, quote(str(show.get('info'))))))

                listings.append(self.drawItem(title = nume_afisare,
                                      action = 'searchSites',
                                      link = new_params,
                                      image = search_icon,
                                      contextMenu = cm))
            
            xbmcplugin.setContent(int(sys.argv[1]), 'episodes')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
    

    def tmdbSearchMenu(self, params={}):
        listings =[]
        get = params.get
        
        if get('tmdbSearchMenu') == 'delete':
            del_search(unquote(get('cuvant')))
            return
        elif get('tmdbSearchMenu') == 'edit':
            keyboard = xbmc.Keyboard(unquote(get('cuvant')))
            keyboard.doModal()
            keyword = keyboard.getText()
            if len(keyword) > 0:
                save_search(keyword)
                xbmc.executebuiltin("Container.Refresh")
            return

        img_tmdb = os.path.join(media, 'tmdb.png')
        if not os.path.exists(img_tmdb): img_tmdb = search_icon
        
        listings.append(self.drawItem(title = '[B][COLOR FF00CED1]Căutare nouă Filme...[/COLOR][/B]',
                                      action = 'openTMDB',
                                      link = {'action_tmdb': 'search_tmdb', 'search_type': 'movie'},
                                      image = img_tmdb))
                                      
        listings.append(self.drawItem(title = '[B][COLOR FF00CED1]Căutare nouă Seriale...[/COLOR][/B]',
                                      action = 'openTMDB',
                                      link = {'action_tmdb': 'search_tmdb', 'search_type': 'tv'},
                                      image = img_tmdb))
                                      
        cautari = get_search()
        if cautari:
            for cautare in cautari[::-1]:
                try:
                    cm =[]
                    term_raw = unquote(cautare[0])
                    
                    search_type = 'multi'
                    clean_query = term_raw
                    
                    # Identificăm tipul și curățăm titlul pentru a rula doar pe motorul specific!
                    if term_raw.endswith(' (Film)'):
                        search_type = 'movie'
                        clean_query = term_raw[:-7]
                    elif term_raw.endswith(' (Serial)'):
                        search_type = 'tv'
                        clean_query = term_raw[:-9]
                    
                    cm.append(self.CM('tmdbSearchMenu', 'edit', cuvant=cautare[0]))
                    cm.append(self.CM('tmdbSearchMenu', 'delete', cuvant=cautare[0]))
                    if self.youtube == '1':
                        cm.append(('Caută în Youtube', 'RunPlugin(%s?action=YoutubeSearch&url=%s)' % (sys.argv[0], quote(clean_query))))
                    
                    link_params = {'action_tmdb': 'search_tmdb', 'search_type': search_type, 'query': clean_query}
                    
                    listings.append(self.drawItem(title = term_raw,
                                      action = 'openTMDB',
                                      link = link_params,
                                      image = search_icon,
                                      contextMenu = cm))
                except: continue

        xbmcplugin.setContent(int(sys.argv[1]), '')
        xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
        xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True, cacheToDisc=False)


# === FUNCTIA OPEN TMDB (FIX IMAGINI EPISOADE + RESTUL NESCHIMBAT) ===
    def openTMDB(self, params={}):
        listings = []
        get = params.get
        action = get('action_tmdb')
        endpoint = unquote(get('endpoint', ''))
        page = int(get('page') or 1)
        
        tmdb_api_key = tmdb_key()
        lang = 'en-US'
        
        tmdb_icon = os.path.join(__settings__.getAddonInfo('path'), 'resources', 'media', 'tmdb.png')
        
        base_poster = 'https://image.tmdb.org/t/p/w500'
        base_fanart = 'https://image.tmdb.org/t/p/w1280'
        
        today = datetime.date.today().strftime('%Y-%m-%d')
        
        if action == 'trakt_warning':
            xbmcgui.Dialog().ok("Atenție Trakt", "Nu ești logat la Trakt!\nPentru a vedea episoadele următoare, te rugăm să te autentifici în Trakt folosind meniul principal al addon-ului.")
            return
        
# === INCEPUT MODIFICARE: FUNCTIE PENTRU DURATA SI LIMBA ROMANA ===
        def _enrich_tmdb_item(item, m_type):
            try:
                tmdb_id = item.get('id')
                # Cerem datele complete in limba romana (ro-RO) pentru Plot si Postere
                url_ro = 'https://api.themoviedb.org/3/%s/%s?api_key=%s&language=ro-RO' % (m_type, tmdb_id, tmdb_key())
                ro_d = fetchData(url_ro, rtype='json')
                if ro_d:
                    if ro_d.get('overview'): item['plot_ro'] = ro_d['overview']
                    if ro_d.get('poster_path'): item['poster_ro'] = ro_d['poster_path']
                    if ro_d.get('backdrop_path'): item['backdrop_ro'] = ro_d['backdrop_path']
                    
                    if m_type == 'movie':
                        item['runtime_enriched'] = ro_d.get('runtime', 0)
                    else:
                        runtimes = ro_d.get('episode_run_time', [])
                        item['runtime_enriched'] = runtimes[0] if runtimes else 0
            except: pass
        # === SFARSIT MODIFICARE ===
        
        if not action:
            listings.append(self.drawItem(title='[B][COLOR FF00CED1]Filme[/COLOR][/B]', action='openTMDB', link={'action_tmdb': 'movies_menu'}, image=tmdb_icon))
            listings.append(self.drawItem(title='[B][COLOR FF00CED1]Seriale[/COLOR][/B]', action='openTMDB', link={'action_tmdb': 'tv_menu'}, image=tmdb_icon))
            
            listings.append(self.drawItem(title='[B][COLOR FF00CED1]Listele mele TMDb[/COLOR][/B]', action='openTMDB', link={'action_tmdb': 'user_lists_menu'}, image=tmdb_icon))
            
            # MODIFICARE: Adaugare Meniu Favorite TMDB
            listings.append(self.drawItem(title='[B][COLOR FFFF69B4]TMDB Favorite[/COLOR][/B]', action='openTMDB', link={'action_tmdb': 'favorites_menu'}, image=fav_icon))
            
            xbmcplugin.setContent(int(sys.argv[1]), '')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
            return

        elif action == 'user_lists_menu':
            username = __settings__.getSetting('tmdb_username').strip().lower()
            if not username:
                xbmcgui.Dialog().ok("TMDb", "Te rugăm să introduci Numele de Utilizator în setările addon-ului.")
                return

            # Scanăm profilul public pentru a găsi ID-urile listelor
            url_profil = 'https://www.themoviedb.org/u/%s/lists' % username
            html = fetchData(url_profil)
            
            if not html or 'Page not found' in html:
                xbmcgui.Dialog().ok("TMDb", "Utilizatorul '%s' nu a fost găsit sau profilul este privat." % username)
                return

            # Găsim ID-urile listelor din HTML-ul profilului
            list_matches = re.findall(r'href="/list/(\d+)(?:-[^"]+)?"', html)
            
            if list_matches:
                seen_ids = set()
                list_details = []
                
                # Functie pentru a lua numele real si numarul de titluri direct de la API
                def _get_list_details(l_id):
                    # Incercam API v4 (liste noi)
                    url_v4 = 'https://api.themoviedb.org/4/list/%s?api_key=%s&language=ro-RO' % (l_id, tmdb_api_key)
                    res = fetchData(url_v4, rtype='json')
                    if res and 'name' in res:
                        list_details.append({
                            'id': l_id,
                            'name': res.get('name', 'Lista %s' % l_id),
                            'description': res.get('description', ''),
                            'count': res.get('total_results') or res.get('item_count') or 0
                        })
                    else:
                        # Fallback la API v3 (liste vechi)
                        url_v3 = 'https://api.themoviedb.org/3/list/%s?api_key=%s&language=ro-RO' % (l_id, tmdb_api_key)
                        res3 = fetchData(url_v3, rtype='json')
                        if res3 and 'name' in res3:
                            list_details.append({
                                'id': l_id,
                                'name': res3.get('name', 'Lista %s' % l_id),
                                'description': res3.get('description', ''),
                                'count': res3.get('item_count', 0)
                            })
                
                # Culegem detaliile foarte rapid cu fire de executie
                threads = []
                for l_id in list_matches:
                    if l_id in seen_ids: continue
                    seen_ids.add(l_id)
                    t = threading.Thread(target=_get_list_details, args=(l_id,))
                    threads.append(t); t.start()
                for t in threads: t.join()
                
                if list_details:
                    for ld in list_details:
                        desc = ld.get('description', '')
                        plot_text = desc or '%s — %s iteme' % (ensure_str(ld['name']), ld['count'])
                        listings.append(self.drawItem(
                            title='[B][COLOR FF00CED1]%s [COLOR yellow]  (%s)[/COLOR][/B]' % (ensure_str(ld['name']), ld['count']),
                            action='openTMDB',
                            link={'action_tmdb': 'tmdb_list_content', 'list_id': ld['id'], 'page': '1',
                                  'info': {'Title': ensure_str(ld['name']), 'Plot': plot_text, 'mediatype': 'video'}},
                            image=tmdb_icon
                        ))
                else:
                    xbmcgui.Dialog().notification("TMDb", "Nu s-au putut extrage detaliile listelor.", tmdb_icon, 5000)
            else:
                xbmcgui.Dialog().notification("TMDb", "Nu am găsit nicio listă PUBLICĂ pe acest profil.", tmdb_icon, 5000)
            
            xbmcplugin.setContent(int(sys.argv[1]), '')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
            return

        elif action == 'favorites_menu':
            # Sub-meniu: Filme si Seriale
            listings.append(self.drawItem(title='[B][COLOR FFFF69B4]Filme Favorite[/COLOR][/B]', action='openTMDB', link={'action_tmdb': 'list_favorites', 'fav_type': 'movie'}, image=fav_icon))
            listings.append(self.drawItem(title='[B][COLOR FFFF69B4]Seriale Favorite[/COLOR][/B]', action='openTMDB', link={'action_tmdb': 'list_favorites', 'fav_type': 'tv'}, image=fav_icon))
            xbmcplugin.setContent(int(sys.argv[1]), '')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
            return

        # === MODIFICARE: LOGICA DE LISTARE FAVORITE TMDB ===
        elif action == 'list_favorites':
            fav_type = get('fav_type')
            site_key = 'tmdb_fav_' + fav_type
            
            
            # Cerem TOATE favoritele
            all_favs = get_fav(all=True)
            
            count_found = 0
            for fav in all_favs:
                try:
                    # FIX: fav[3] este coloana 'info' in baza de date, nu fav[2]
                    # Structura: (id, url, title, info, date)
                    raw_data = fav[3]
                    
                    try:
                        fav_data = eval(raw_data)
                    except:
                        continue

                    current_site = fav_data.get('site')
                    
                    if current_site == site_key:
                        count_found += 1
                        info = fav_data.get('info', {})
                        tmdb_id = info.get('tmdb_id')
                        # --- FIX: Extragem ID-ul pentru favoritele vechi ---
                        if not tmdb_id:
                            try:
                                # URL-ul unic este salvat sub forma 'tmdb_tv_12345'
                                tmdb_id = str(fav[1]).split('_')[-1]
                            except:
                                pass
                        # ----------------------------------------------------
                        title = info.get('Title') or fav[2]
                        
                        # FIX POSTER: Cautam in mai multe chei posibile salvate din TMDb
                        poster = info.get('Poster') or info.get('poster') or info.get('poster_path') or info.get('thumb')
                        
                        # Daca cumva in DB posterul s-a salvat encoded (ex: %2F), il decodam
                        if poster and '%' in poster:
                            poster = unquote(poster)
                            
                        # Fallback la iconita default de favorite
                        if not poster:
                            poster = fav_icon
                        
                        cm = []
                        # Adaugam optiunea de stergere
                        # URL-ul unic este fav[1] (coloana url din tabel)
                        unique_url = fav[1] 
                        cm.append(('[B][COLOR FFFF69B4]Sterge din TMDB Favorite[/COLOR][/B]', 'RunPlugin(%s?action=tmdb_fav&mode=remove&url=%s&title=%s)' % (sys.argv[0], quote(unique_url), quote(title))))
                        
                        # Actiunea la click
                        if fav_type == 'movie':
                            action_link = {'searchSites': 'cuvant', 'cuvant': title, 'info': str(info), 'tmdb_id': tmdb_id, 'Stype': self.sstype}
                            act = 'searchSites'
                        else:
                            # --- FIX: Adăugăm fanart și plot ca să nu apară meniul golaș ---
                            fanart = info.get('Fanart') or ''
                            plot = info.get('Plot') or ''
                            action_link = {
                                'action_tmdb': 'tv_seasons', 
                                'tmdb_id': tmdb_id, 
                                'show_title': quote(title), 
                                'poster': quote(poster), 
                                'fanart': quote(fanart),
                                'plot': quote(plot),
                                'info': str(info)
                            }
                            act = 'openTMDB'
                            
                        listings.append(self.drawItem(title=title, action=act, link=action_link, image=poster, contextMenu=cm))
                except Exception as e: 
                    continue


            xbmcplugin.setContent(int(sys.argv[1]), 'movies' if fav_type == 'movie' else 'tvshows')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
            return

        elif action == 'movies_menu':
            # === BUTON CĂUTARE FILME ===
            listings.append(self.drawItem(title='[B][COLOR FF00CEA1]Caută Filme[/COLOR][/B]', action='openTMDB', link={'action_tmdb': 'search_tmdb', 'search_type': 'movie'}, image=tmdb_icon))
            cats = [
                ('[B][COLOR FFFDBD01]Trending (Azi)[/COLOR][/B]', 'trending/movie/day'),
                ('[B][COLOR FF00CED1]Trending[/COLOR] (Saptamana asta)[/B]', 'trending/movie/week'),
                ('[B][COLOR FF00CED1]Popular[/COLOR] (All Time)[/B]', 'movie/popular'),
                ('[B][COLOR FF00CED1]In Cinematografe[/COLOR] (Acum)[/B]', 'movie/now_playing'),
                ('[B][COLOR FF00CED1]Upcoming[/COLOR] (Vin Curand)[/B]', 'discover/movie?primary_release_date.gte=%s&sort_by=primary_release_date.asc&with_release_type=2|3|4&with_runtime.gte=80&popularity.gte=40' % today),
                ('[B][COLOR FF00CED1]Blockbusters[/COLOR] (Lansate)[/B]', 'discover/movie?sort_by=revenue.desc&primary_release_date.lte=%s' % today),
                ('[B][COLOR FF00CED1]Top Rated[/COLOR] (Cele mai apreciate)[/B]', 'movie/top_rated'),
                ('[B][COLOR FF00CED1]Comedy[/COLOR] (Comedie)[/B]', 'discover/movie?with_genres=35&sort_by=popularity.desc'),
                ('[B][COLOR FF00CED1]Romance[/COLOR] (Dragoste)[/B]', 'discover/movie?with_genres=10749&sort_by=popularity.desc'),
                ('[B][COLOR FF00CED1]Actiune & Aventura[/COLOR][/B]', 'discover/movie?with_genres=28,12&sort_by=popularity.desc'),
                ('[B][COLOR FF00CED1]Animatie[/COLOR][/B]', 'discover/movie?with_genres=16&sort_by=popularity.desc'),
                ('[B][COLOR FF00CED1]Horror & Thriller[/COLOR][/B]', 'discover/movie?with_genres=27,53&sort_by=popularity.desc')
            ]
            for name, ep in cats:
                listings.append(self.drawItem(title=name, action='openTMDB', link={'action_tmdb': 'list_content', 'endpoint': ep, 'mediatype': 'movie'}, image=tmdb_icon))
            xbmcplugin.setContent(int(sys.argv[1]), '')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
            return

        elif action == 'tv_menu':
            from . import trakt
            trakt_icon = os.path.join(__settings__.getAddonInfo('path'), 'resources', 'media', 'trakt.png')

            # === BUTON CĂUTARE SERIALE ===
            listings.append(self.drawItem(title='[B][COLOR FF00CEA1]Caută Seriale[/COLOR][/B]', action='openTMDB', link={'action_tmdb': 'search_tmdb', 'search_type': 'tv'}, image=tmdb_icon))
            
            # === NEXT EPISODES (TRAKT) ===
            if trakt.getTraktCredentialsInfo():
                listings.append(self.drawItem(title='[B][COLOR FF33CCFF]Next Episodes[/COLOR][/B]', action='openTrakt', link={'openTrakt': 'calendar'}, image=trakt_icon))
            else:
                listings.append(self.drawItem(title='[B][COLOR FF33CCFF]Next Episodes[/COLOR][/B] [COLOR gray](Necesită logare)[/COLOR]', action='openTMDB', link={'action_tmdb': 'trakt_warning'}, image=trakt_icon))

            # === TRENDING (AZI) ===
            listings.append(self.drawItem(title='[B][COLOR FFFDBD01]Trending (Azi)[/COLOR][/B]', action='openTMDB', link={'action_tmdb': 'list_content', 'endpoint': 'trending/tv/day', 'mediatype': 'tv'}, image=tmdb_icon))

            cats = [
                ('[B][COLOR FF00CED1]Trending[/COLOR] (Saptamana asta)[/B]', 'trending/tv/week'),
                ('[B][COLOR FF00CED1]Popular[/COLOR] (All Time)[/B]', 'tv/popular'),
                ('[B][COLOR FF00CED1]Airing Today[/COLOR] (Noi Azi)[/B]', 'tv/airing_today'),
                ('[B][COLOR FF00CED1]On The Air[/COLOR] (Saptamana asta)[/B]', 'tv/on_the_air'),
                ('[B][COLOR FF00CED1]Top Rated[/COLOR][/B]', 'tv/top_rated'),
                ('[B][COLOR FF00CED1]Seriale Noi[/COLOR] (Premiere)[/B]', 'discover/tv?sort_by=first_air_date.desc&first_air_date.lte=%s' % today),
                ('[B][COLOR FF00CED1]Upcoming[/COLOR] (Vor aparea)[/B]', 'discover/tv?sort_by=first_air_date.asc&first_air_date.gte=%s' % today),
                ('[B][COLOR FF00CED1]Comedy[/COLOR] (Comedie)[/B]', 'discover/tv?with_genres=35&sort_by=popularity.desc'),
                ('[B][COLOR FF00CED1]Romance[/COLOR] (Dragoste)[/B]', 'discover/tv?with_genres=10749&sort_by=popularity.desc'),
                ('[B][COLOR FF00CED1]Sci-Fi & Fantasy[/COLOR][/B]', 'discover/tv?with_genres=10765&sort_by=popularity.desc'),
                ('[B][COLOR FF00CED1]Action & Adventure[/COLOR][/B]', 'discover/tv?with_genres=10759&sort_by=popularity.desc')
            ]
            for name, ep in cats:
                listings.append(self.drawItem(title=name, action='openTMDB', link={'action_tmdb': 'list_content', 'endpoint': ep, 'mediatype': 'tv'}, image=tmdb_icon))
            xbmcplugin.setContent(int(sys.argv[1]), '')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
            return

# === CĂUTARE TMDB ===
        elif action == 'search_tmdb':
            search_type = get('search_type', 'movie')
            query = get('query', '')
            
            # --- START CACHE TRICK PENTRU REFRESH ---
            win = xbmcgui.Window(10000)
            cache_key = 'mrsp_tmdb_search_' + search_type
            
            if not query:
                container_path = xbmc.getInfoLabel('Container.FolderPath')
                cached_query = win.getProperty(cache_key)
                
                # Dacă URL-ul e gol de query, dar avem cache salvat, e un Refresh nativ Kodi
                is_refresh = cached_query and ('action_tmdb=search_tmdb' in container_path) and ('query=' not in container_path)
                
                if is_refresh:
                    query = cached_query
                else:
                    prompt_text = 'Filme' if search_type == 'movie' else ('Seriale' if search_type == 'tv' else 'Filme și Seriale')
                    keyboard = xbmc.Keyboard('', 'Caută %s:' % prompt_text)
                    keyboard.doModal()
                    if keyboard.isConfirmed():
                        query = keyboard.getText().strip()
                        if query:
                            win.setProperty(cache_key, query)
                            # Permitem codului sa continue normal in loc sa facem Update!
                        else:
                            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=False)
                            return
                    else:
                        xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=False)
                        return
            else:
                win.setProperty(cache_key, query)
                
            if not query: return
            # --- SFARSIT CACHE TRICK ---
            
            # SALVARE ÎN ISTORIC CU ETICHETĂ (Film / Serial)
            
            # SALVARE ÎN ISTORIC CU ETICHETĂ (Film / Serial)
            save_term = query
            if search_type == 'movie' and not query.endswith(' (Film)'):
                save_term = query + ' (Film)'
            elif search_type == 'tv' and not query.endswith(' (Serial)'):
                save_term = query + ' (Serial)'
                
            save_search(save_term)
            
            page = int(get('page') or 1)
            xbmcplugin.setContent(int(sys.argv[1]), 'movies' if search_type == 'movie' else ('tvshows' if search_type == 'tv' else 'videos'))
            
            # FOLOSIM MOTORUL CORECT PENTRU FILME SAU SERIALE (Evităm bug-ul cu "multi")
            if search_type == 'multi':
                url = 'https://api.themoviedb.org/3/search/multi?api_key=%s&language=en-US&query=%s&page=%s' % (tmdb_api_key, quote(query), page)
            else:
                url = 'https://api.themoviedb.org/3/search/%s?api_key=%s&language=en-US&query=%s&page=%s' % (search_type, tmdb_api_key, quote(query), page)
                
            data = fetchData(url, rtype='json')
            if not data: return
            results = data.get('results',[])

            threads =[]
            for item in results:
                m_type = item.get('media_type') or ('movie' if search_type == 'movie' else 'tv')
                if m_type not in ['movie', 'tv']: continue
                t = threading.Thread(target=_enrich_tmdb_item, args=(item, m_type))
                t.start(); threads.append(t)
            for t in threads: t.join()
            
            for item in results:
                try:
                    m_type = item.get('media_type') or ('movie' if search_type == 'movie' else 'tv')
                    if m_type not in ['movie', 'tv']: continue
                    
                    # Titlu din request-ul EN
                    title_en = item.get('title') or item.get('name') or item.get('original_title') or item.get('original_name')
                    
                    # Plot/Poze din request-ul RO
                    overview_ro = item.get('plot_ro') or item.get('overview') or ''
                    p_path = item.get('poster_ro') or item.get('poster_path')
                    b_path = item.get('backdrop_ro') or item.get('backdrop_path')
                    
                    poster = base_poster + p_path if p_path else tmdb_icon
                    backdrop = base_fanart + b_path if b_path else ''
                    release_date = item.get('release_date') or item.get('first_air_date') or ''
                    year = release_date[:4] if release_date else ''
                    rating = str(item.get('vote_average', '0.0'))[:3]
                    tmdb_id = str(item.get('id'))
                    
                    # === LOGICA UPCOMING PENTRU TMDB ===
                    is_upcoming = False
                    if release_date and release_date > today:
                        is_upcoming = True
                    elif not release_date:
                        is_upcoming = True # Daca n-are data, e nelansat

                    if is_upcoming:
                        display_title = '[COLOR FFE238EC][B]%s[/B][/COLOR]' % ensure_str(title_en)
                        if release_date:
                            display_title += ' [COLOR yellow](%s)[/COLOR]' % ensure_str(release_date)
                    else:
                        display_title = '[B]%s[/B]' % ensure_str(title_en)
                        if year: 
                            display_title += ' [B][COLOR yellow](%s)[/COLOR][/B]' % ensure_str(year)
                    # ===================================
                    
                    kodi_type = 'movie' if m_type == 'movie' else 'tvshow'
                    duration_sec = int(item.get('runtime_enriched', 0)) * 60

                    info_display = {
                        'Title': ensure_str(title_en), 'Year': ensure_str(year), 'Plot': ensure_str(overview_ro),
                        'Rating': float(rating) if rating else 0.0, 'Premiered': ensure_str(release_date),
                        'Duration': duration_sec, 'mediatype': ensure_str(kodi_type),
                        'Poster': ensure_str(poster), 'Fanart': ensure_str(backdrop), 'tmdb_id': ensure_str(tmdb_id)
                    }
                    
                    if m_type == 'movie':
                        s_params = {'searchSites': 'cuvant', 'cuvant': ensure_str(title_en), 'info': str(info_display), 'tmdb_id': ensure_str(tmdb_id), 'Stype': self.sstype}
                        next_act = 'searchSites'
                    else:
                        info_display['TVShowTitle'] = ensure_str(title_en)
                        s_params = {'action_tmdb': 'tv_seasons', 'tmdb_id': ensure_str(tmdb_id), 'show_title': quote(ensure_str(title_en)), 'poster': quote(ensure_str(poster)), 'info': str(info_display)}
                        next_act = 'openTMDB'
                    
                    cm =[]
                    site_type = 'tmdb_fav_%s' % m_type
                    unique_url = 'tmdb_%s_%s' % (m_type, tmdb_id)
                    if get_fav(unique_url):
                        cm.append(('[B][COLOR FFFF69B4]Șterge din TMDB Favorite[/COLOR][/B]', 'RunPlugin(%s?action=tmdb_fav&mode=remove&url=%s&title=%s)' % (sys.argv[0], quote(unique_url), quote(ensure_str(title_en)))))
                    else:
                        cm.append(('[B][COLOR FFFF69B4]Adaugă la TMDB Favorite[/COLOR][/B]', 'RunPlugin(%s?action=tmdb_fav&mode=add&url=%s&title=%s&site=%s&info=%s)' % (sys.argv[0], quote(unique_url), quote(ensure_str(title_en)), site_type, quote(str(info_display)))))
                    
                    listings.append(self.drawItem(title=display_title, action=next_act, link=s_params, image=poster, contextMenu=cm))
                except: pass
            
            total_pages = int(data.get('total_pages', 0))
            if page < total_pages:
                listings.append(self.drawItem(title='[B][COLOR orange]Next >> (%d)[/COLOR][/B]' % (page + 1), action='openTMDB', link={'action_tmdb': 'search_tmdb', 'search_type': search_type, 'query': query, 'page': str(page + 1)}, image=next_icon))
            
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
            return

        elif action == 'list_content':
            mediatype_force = get('mediatype')
            xbmcplugin.setContent(int(sys.argv[1]), 'movies' if mediatype_force == 'movie' else 'tvshows')
            url_base_api = 'https://api.themoviedb.org/3/%s' % endpoint
            sep = '&' if '?' in url_base_api else '?'
            
            # ---> AICI: Cerem lista principala in engleza pentru a obtine Titlul in EN
            url = '%s%sapi_key=%s&language=en-US&page=%s' % (url_base_api, sep, tmdb_api_key, page)
            data = fetchData(url, rtype='json')
            if not data: return
            results = data.get('results',[])

            m_type_force = 'movie' if mediatype_force == 'movie' else 'tv'
            threads =[]
            for item in results:
                t = threading.Thread(target=_enrich_tmdb_item, args=(item, m_type_force))
                t.start(); threads.append(t)
            for t in threads: t.join()

            for item in results:
                try:
                    # Item-ul principal vine din lista EN, deci luam title sau original_title
                    title_en = item.get('title') or item.get('name') or item.get('original_title') or item.get('original_name')
                    
                    # Luam Plot-ul si Pozele din obiectul imbogatit (care a fost cerut in RO)
                    overview_ro = item.get('plot_ro') or item.get('overview') or ''
                    p_path = item.get('poster_ro') or item.get('poster_path')
                    b_path = item.get('backdrop_ro') or item.get('backdrop_path')
                    
                    poster = base_poster + p_path if p_path else tmdb_icon
                    backdrop = base_fanart + b_path if b_path else ''
                    release_date = item.get('release_date') or item.get('first_air_date') or ''
                    year = release_date[:4] if release_date else ''
                    rating = str(item.get('vote_average', '0.0'))[:3]
                    tmdb_id = str(item.get('id'))
                    
                    # === LOGICA UPCOMING PENTRU TMDB CATEGORII ===
                    is_upcoming = False
                    if release_date and release_date > today:
                        is_upcoming = True
                    elif not release_date:
                        is_upcoming = True

                    if is_upcoming:
                        display_title = '[COLOR FFE238EC][B]%s[/B][/COLOR]' % ensure_str(title_en)
                        if release_date:
                            display_title += ' [COLOR yellow](%s)[/COLOR]' % ensure_str(release_date)
                    else:
                        display_title = '[B]%s[/B]' % ensure_str(title_en)
                        if year: 
                            display_title += ' [B][COLOR yellow](%s)[/COLOR][/B]' % ensure_str(year)
                    # =============================================

                    info_display = {
                        'Title': ensure_str(title_en), 'Year': ensure_str(year), 'Plot': ensure_str(overview_ro),
                        'Rating': float(rating) if rating else 0.0, 'Premiered': ensure_str(release_date),
                        'Duration': int(item.get('runtime_enriched', 0)) * 60,
                        'mediatype': ensure_str('movie' if mediatype_force == 'movie' else 'tvshow'),
                        'Poster': ensure_str(poster), 'Fanart': ensure_str(backdrop), 'tmdb_id': ensure_str(tmdb_id)
                    }

                    if mediatype_force == 'movie':
                        s_params = {'searchSites': 'cuvant', 'cuvant': ensure_str(title_en), 'info': str(info_display), 'tmdb_id': ensure_str(tmdb_id), 'Stype': self.sstype}
                        next_act = 'searchSites'
                    else:
                        info_display['TVShowTitle'] = ensure_str(title_en)
                        s_params = {'action_tmdb': 'tv_seasons', 'tmdb_id': ensure_str(tmdb_id), 'show_title': quote(ensure_str(title_en)), 'poster': quote(ensure_str(poster)), 'info': str(info_display)}
                        next_act = 'openTMDB'

                    cm =[]
                    site_type = 'tmdb_fav_%s' % m_type_force
                    unique_url = 'tmdb_%s_%s' % (m_type_force, tmdb_id)
                    if get_fav(unique_url):
                        cm.append(('[B][COLOR FFFF69B4]Șterge din TMDB Favorite[/COLOR][/B]', 'RunPlugin(%s?action=tmdb_fav&mode=remove&url=%s&title=%s)' % (sys.argv[0], quote(unique_url), quote(ensure_str(title_en)))))
                    else:
                        cm.append(('[B][COLOR FFFF69B4]Adaugă la TMDB Favorite[/COLOR][/B]', 'RunPlugin(%s?action=tmdb_fav&mode=add&url=%s&title=%s&site=%s&info=%s)' % (sys.argv[0], quote(unique_url), quote(ensure_str(title_en)), site_type, quote(str(info_display)))))
                    
                    listings.append(self.drawItem(title=display_title, action=next_act, link=s_params, image=poster, contextMenu=cm))
                except: pass

            if page < int(data.get('total_pages', 0)):
                listings.append(self.drawItem(title='[B][COLOR orange]Next >> (%d)[/COLOR][/B]' % (page + 1), action='openTMDB', link={'action_tmdb': 'list_content', 'endpoint': endpoint, 'page': str(page + 1), 'mediatype': mediatype_force}, image=next_icon))

            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
            return

        elif action == 'tmdb_list_content':
            list_id = get('list_id')
            page = int(get('page') or 1)
            
            # ---> Cerem lista in limba en-US
            url = 'https://api.themoviedb.org/4/list/%s?api_key=%s&language=en-US&page=%s' % (list_id, tmdb_api_key, page)
            data = fetchData(url, rtype='json')
            
            is_v4 = True
            if not data or 'results' not in data:
                url_v3 = 'https://api.themoviedb.org/3/list/%s?api_key=%s&language=en-US' % (list_id, tmdb_api_key)
                data = fetchData(url_v3, rtype='json')
                is_v4 = False
                
            if not data: return
            
            if is_v4:
                results = data.get('results', [])
                total_pages = int(data.get('total_pages', 1))
            else:
                # Paginare manuală pentru API v3 (dacă trimite toate cele 100+ de filme odată)
                all_items = data.get('items', [])
                per_page = 20
                total_pages = (len(all_items) + per_page - 1) // per_page if len(all_items) > 0 else 1
                start_idx = (page - 1) * per_page
                end_idx = start_idx + per_page
                results = all_items[start_idx:end_idx]

            # Functie interna imbunatatita pentru Plot si Imagini in ROMANA
            def _enrich_list_item_ro_full(item, m_type):
                try:
                    t_id = item.get('id')
                    url_ro = 'https://api.themoviedb.org/3/%s/%s?api_key=%s&language=ro-RO' % (m_type, t_id, tmdb_api_key)
                    ro_d = fetchData(url_ro, rtype='json')
                    if ro_d:
                        if ro_d.get('overview'): item['plot_ro'] = ro_d['overview']
                        if ro_d.get('poster_path'): item['poster_ro'] = ro_d['poster_path']
                        if ro_d.get('backdrop_path'): item['backdrop_ro'] = ro_d['backdrop_path']
                        
                        if m_type == 'movie':
                            item['runtime_enriched'] = ro_d.get('runtime', 0)
                        else:
                            runtimes = ro_d.get('episode_run_time', [])
                            item['runtime_enriched'] = runtimes[0] if runtimes else 0
                except: pass

            threads = []
            for item in results:
                m_type = item.get('media_type', 'movie')
                t = threading.Thread(target=_enrich_list_item_ro_full, args=(item, m_type))
                threads.append(t); t.start()
            for t in threads: t.join()

            for item in results:
                try:
                    m_type = item.get('media_type') or 'movie'
                    kodi_type = 'movie' if m_type == 'movie' else 'tvshow'
                    
                    # Titlul ramane in EN
                    title_en = item.get('title') or item.get('name') or item.get('original_title') or item.get('original_name')
                    # Descrierea va lua varianta in romana imbogatita de firele de executie
                    overview_ro = item.get('plot_ro') or item.get('overview') or ''
                    
                    poster_path = item.get('poster_ro') or item.get('poster_path')
                    backdrop_path = item.get('backdrop_ro') or item.get('backdrop_path')
                    
                    poster = base_poster + poster_path if poster_path else tmdb_icon
                    backdrop = base_fanart + backdrop_path if backdrop_path else ''
                    
                    release_date = item.get('release_date') or item.get('first_air_date') or ''
                    year = release_date[:4] if release_date else ''
                    rating = str(item.get('vote_average', '0.0'))[:3]
                    tmdb_id = str(item.get('id'))

                    # === LOGICA UPCOMING PENTRU TMDB LISTE PERSONALE ===
                    is_upcoming = False
                    if release_date and release_date > today:
                        is_upcoming = True
                    elif not release_date:
                        is_upcoming = True

                    if is_upcoming:
                        display_title = '[COLOR FFE238EC][B]%s[/B][/COLOR]' % ensure_str(title_en)
                        if release_date:
                            display_title += ' [COLOR yellow](%s)[/COLOR]' % ensure_str(release_date)
                    else:
                        display_title = '[B]%s[/B]' % ensure_str(title_en)
                        if year: 
                            display_title += ' [COLOR yellow](%s)[/COLOR]' % ensure_str(year)
                    # ===================================================

                    info_display = {
                        'Title': ensure_str(title_en), 
                        'Year': ensure_str(year), 
                        'Plot': ensure_str(overview_ro), 
                        'Rating': float(rating) if rating else 0.0, 
                        'Premiered': ensure_str(release_date),
                        'Duration': int(item.get('runtime_enriched', 0)) * 60,
                        'mediatype': ensure_str(kodi_type), 
                        'Poster': ensure_str(poster),
                        'Fanart': ensure_str(backdrop), 
                        'tmdb_id': ensure_str(tmdb_id)
                    }

                    if kodi_type == 'movie':
                        s_params = {'searchSites': 'cuvant', 'cuvant': ensure_str(title_en), 'info': str(info_display), 'tmdb_id': tmdb_id, 'Stype': self.sstype}
                        next_act = 'searchSites'
                    else:
                        info_display['TVShowTitle'] = ensure_str(title_en)
                        s_params = {'action_tmdb': 'tv_seasons', 'tmdb_id': tmdb_id, 'show_title': quote(ensure_str(title_en)), 'poster': quote(ensure_str(poster)), 'info': str(info_display)}
                        next_act = 'openTMDB'

                    cm =[]
                    m_type_force = 'movie' if kodi_type == 'movie' else 'tv'
                    site_type = 'tmdb_fav_%s' % m_type_force
                    unique_url = 'tmdb_%s_%s' % (m_type_force, tmdb_id)
                    if get_fav(unique_url):
                        cm.append(('[B][COLOR FFFF69B4]Șterge din TMDB Favorite[/COLOR][/B]', 'RunPlugin(%s?action=tmdb_fav&mode=remove&url=%s&title=%s)' % (sys.argv[0], quote(unique_url), quote(ensure_str(title_en)))))
                    else:
                        cm.append(('[B][COLOR FFFF69B4]Adaugă la TMDB Favorite[/COLOR][/B]', 'RunPlugin(%s?action=tmdb_fav&mode=add&url=%s&title=%s&site=%s&info=%s)' % (sys.argv[0], quote(unique_url), quote(ensure_str(title_en)), site_type, quote(str(info_display)))))

                    listings.append(self.drawItem(title=display_title, action=next_act, link=s_params, image=poster, contextMenu=cm))
                except: continue

            # ADAUGARE BUTON NEXT PENTRU PAGINARE
            if page < total_pages:
                listings.append(self.drawItem(
                    title='[B][COLOR orange]Next >> (%d)[/COLOR][/B]' % (page + 1),
                    action='openTMDB',
                    link={'action_tmdb': 'tmdb_list_content', 'list_id': list_id, 'page': str(page + 1)},
                    image=next_icon
                ))

            xbmcplugin.setContent(int(sys.argv[1]), 'movies')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
            return

        elif action == 'tv_seasons':
            xbmcplugin.setContent(int(sys.argv[1]), 'seasons')
            
            show_id = get('tmdb_id')
            show_title = unquote(get('show_title'))
            show_poster = unquote(get('poster'))
            show_fanart = unquote(get('fanart'))
            
            # Preluam plot-ul general trimis anterior
            show_plot_fallback = unquote(get('plot') or '').replace('+', ' ')
            
            show_rating = get('rating', '')
            show_year = get('year', '')
            
            # 1. Cerem structura serialului in EN (pentru titluri EN)
            url = 'https://api.themoviedb.org/3/tv/%s?api_key=%s&language=en-US' % (show_id, tmdb_api_key)
            data = fetchData(url, rtype='json')
            if not data: return
            
            # 2. Cerem si datele generale ale serialului in RO pentru un fallback de plot sigur
            url_ro_main = 'https://api.themoviedb.org/3/tv/%s?api_key=%s&language=ro-RO' % (show_id, tmdb_api_key)
            ro_main_data = fetchData(url_ro_main, rtype='json')
            show_plot_ro = ro_main_data.get('overview') if (ro_main_data and ro_main_data.get('overview')) else show_plot_fallback

            seasons = data.get('seasons', [])

            # 3. Functie pentru a lua descrierile si posterele sezoanelor in RO
            def _enrich_season_ro(s_item):
                try:
                    s_num_req = s_item.get('season_number')
                    # Încercăm RO
                    url_ro = 'https://api.themoviedb.org/3/tv/%s/season/%s?api_key=%s&language=ro-RO' % (show_id, s_num_req, tmdb_api_key)
                    ro_s = fetchData(url_ro, rtype='json')
                    if ro_s:
                        if ro_s.get('overview') and ro_s['overview'].strip() != "":
                            s_item['plot_ro'] = ro_s['overview']
                        if ro_s.get('poster_path'):
                            s_item['poster_ro'] = ro_s['poster_path']
                    
                    # Fallback EN dacă RO lipsește
                    if not s_item.get('plot_ro'):
                        url_en = 'https://api.themoviedb.org/3/tv/%s/season/%s?api_key=%s&language=en-US' % (show_id, s_num_req, tmdb_api_key)
                        en_s = fetchData(url_en, rtype='json')
                        if en_s and en_s.get('overview') and en_s['overview'].strip() != "":
                            s_item['plot_en'] = en_s['overview']
                except: pass

            threads = []
            for s in seasons:
                t = threading.Thread(target=_enrich_season_ro, args=(s,))
                t.start(); threads.append(t)
            for t in threads: t.join()
            
            # 4. Constructie lista sezoane
            for season in seasons:
                s_num = season.get('season_number')
                if s_num == 0: continue 
                
                s_name = season.get('name')
                ep_count = season.get('episode_count')
                s_air_date = season.get('air_date')
                s_year = s_air_date[:4] if s_air_date else show_year
                
                # --- LOGICA IERARHICA FALLBACK PLOT ---
                # Ordine: Plot RO Sezon -> Plot EN Sezon -> Plot RO Serial -> Plot EN Serial
                s_overview = season.get('plot_ro') or ''
                if not s_overview or s_overview.strip() == '':
                    s_overview = season.get('plot_en') or ''
                if not s_overview or s_overview.strip() == '':
                    s_overview = season.get('overview') or ''
                if not s_overview or s_overview.strip() == '':
                    s_overview = show_plot_ro or ''
                if not s_overview or s_overview.strip() == '':
                    s_overview = data.get('overview') or ''
                
                if s_overview: s_overview = s_overview.replace('+', ' ')
                
                # Imagini
                p_path = season.get('poster_ro') or season.get('poster_path')
                s_poster = base_poster + p_path if p_path else show_poster

                is_upcoming = False
                if s_air_date and s_air_date > today: is_upcoming = True
                
                if is_upcoming:
                    title_disp = '[COLOR FFE238EC][B]%s[/B][/COLOR] [COLOR orange](%s ep)[/COLOR]' % (ensure_str(s_name), ep_count)
                    if s_year: title_disp += ' [B][COLOR yellow](%s)[/COLOR][/B]' % ensure_str(s_year)
                else:
                    title_disp = '[B]%s[/B] [COLOR orange](%s ep)[/COLOR]' % (ensure_str(s_name), ep_count)
                    if s_year: title_disp += ' [B][COLOR yellow](%s)[/COLOR][/B]' % ensure_str(s_year)
                
                info_season = {
                    'Title': ensure_str(s_name),
                    'TVShowTitle': ensure_str(show_title),
                    'Season': int(s_num),
                    'Plot': ensure_str(s_overview),
                    'Rating': float(show_rating) if show_rating else 0.0,
                    'Premiered': ensure_str(s_air_date),
                    'Poster': ensure_str(s_poster),
                    'Fanart': ensure_str(show_fanart),
                    'mediatype': 'season',
                    'tmdb_id': str(show_id),
                    'episode_count': ep_count
                }
                
                params_ep = {
                    'action_tmdb': 'tv_episodes',
                    'tmdb_id': str(show_id),
                    'season': str(s_num),
                    'show_title': quote(ensure_str(show_title)),
                    'poster': quote(ensure_str(s_poster)), 
                    'fanart': quote(ensure_str(show_fanart)),
                    'plot': quote(ensure_str(s_overview)),
                    'rating': str(show_rating),
                    'info': str(info_season)
                }
                
                listings.append(self.drawItem(title=title_disp, action='openTMDB', link=params_ep, image=s_poster))
                
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
            return

        elif action == 'tv_episodes':
            xbmcplugin.setContent(int(sys.argv[1]), 'episodes')
            
            show_id = get('tmdb_id')
            season_num = get('season')
            
            # === FIX DOUBLE ENCODING ===
            raw_title = get('show_title') or ''
            show_title = unquote(unquote(raw_title)).replace('+', ' ')
            
            raw_poster = get('poster') or ''
            season_poster = unquote(unquote(raw_poster))
            
            raw_fanart = get('fanart') or ''
            show_fanart = unquote(unquote(raw_fanart))
            # ===========================
            
            s_rating = get('rating', '')
            
            url = 'https://api.themoviedb.org/3/tv/%s/season/%s?api_key=%s&language=%s' % (show_id, season_num, tmdb_api_key, lang)
            data = fetchData(url, rtype='json')
            if not data: return
            
            episodes = data.get('episodes', [])
            
            # Luam descrierile episoadelor in RO
            # 1. FUNCTIA DE ENRICHMENT REPARATA (Cere acum RO)
            def _enrich_ep_ro(ep):
                try:
                    # Cerem explicit in romana
                    url_ep_ro = 'https://api.themoviedb.org/3/tv/%s/season/%s/episode/%s?api_key=%s&language=ro-RO' % (show_id, season_num, ep.get('episode_number'), tmdb_api_key)
                    res_ep = fetchData(url_ep_ro, rtype='json')
                    # Daca TMDb returneaza un plot valid in RO, il salvam separat
                    if res_ep and res_ep.get('overview') and res_ep.get('overview').strip() != "":
                        ep['plot_ro'] = res_ep['overview']
                except: pass
                
            threads = []
            for ep in episodes:
                t = threading.Thread(target=_enrich_ep_ro, args=(ep,)); t.start(); threads.append(t)
            for t in threads: t.join()
            
            for ep in episodes:
                try:
                    ep_num = ep.get('episode_number')
                    ep_name = ep.get('name')
                    
                    # 2. LOGICA PLOT REPARATA (RO cu fallback EN)
                    # ep.get('plot_ro') vine din functia de mai sus (RO)
                    # ep.get('overview') este plotul default venit din lista (EN)
                    overview = ep.get('plot_ro') or ep.get('overview') or ''
                    if overview: overview = overview.replace('+', ' ')
                    
                    air_date = ep.get('air_date')
                    rating = str(ep.get('vote_average', 0.0))[:3]
                    if rating == '0.0' and s_rating: rating = s_rating 
                    
                    runtime_min = ep.get('runtime')
                    duration_sec = (runtime_min * 60) if runtime_min else 0
                    
                    # 3. MODIFICARE 1x01 PENTRU LISTA
                    ep_code_display = '%dx%02d' % (int(season_num), int(ep_num))
                    is_upcoming = False
                    if air_date and air_date > today: is_upcoming = True
                    
                    if is_upcoming:
                        display_title = '[COLOR FFE238EC][B]%s[/B] - %s[/COLOR]' % (ep_code_display, ep_name)
                        if air_date: display_title += ' [COLOR yellow](%s)[/COLOR]' % air_date
                    else:
                        display_title = '[COLOR white][B]%s[/B][/COLOR] - %s' % (ep_code_display, ep_name)

                    search_term = '%s %s' % (show_title, 'S%02dE%02d' % (int(season_num), int(ep_num)))
                    
                    ep_path = ep.get('still_path')
                    if ep_path: still = 'https://image.tmdb.org/t/p/w500' + ep_path
                    else:
                        if season_poster: still = season_poster
                        elif show_fanart: still = show_fanart
                        else: still = tmdb_icon

                    # 4. METADATE PENTRU LISTA SI POV
                    info_dict = {
                        'Title': ep_name, # Curat pt POV
                        'TVShowTitle': show_title,
                        'Season': int(season_num),
                        'Episode': int(ep_num),
                        'Plot': overview, # Aici va fi RO (sau EN daca RO nu exista)
                        'Premiered': air_date,
                        'Rating': float(rating) if rating else 0.0,
                        'Duration': duration_sec,
                        'mediatype': 'episode',
                        'tmdb_id': show_id
                    }
                    
                    search_params = {
                        'searchSites': 'cuvant',
                        'cuvant': search_term,
                        'info': str(info_dict),
                        'tmdb_id': show_id,
                        'Stype': self.sstype
                    }
                    
                    cm = []
                    cm.append(('Cauta Variante', 'Container.Update(%s?action=searchSites&modalitate=edit&query=%s&Stype=%s)' % (sys.argv[0], quote(search_term), self.sstype)))

                    listings.append(self.drawItem(
                        title=display_title,
                        action='searchSites',
                        link=search_params,
                        image=still,
                        contextMenu=cm
                    ))
                except Exception as e:
                    pass
                
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
            return

    def tmdb_fav(self, params={}):
        get = params.get
        mode = get('mode')
        url = unquote(get('url'))
        title = unquote(get('title'))
                
        if mode == 'add':
            info = unquote(get('info'))
            site = get('site') # tmdb_fav_movie sau tmdb_fav_tv
            
            try:
                # Verificam daca info este un string valid de dictionar
                info_dict = eval(info)
                
                fav_data = {
                    'site': site,
                    'nume': title,
                    'link': url, 
                    'info': info_dict
                }
                
                # Salvam silentios in DB
                save_fav(title, url, fav_data, silent=True)
                xbmcgui.Dialog().notification('[B][COLOR FFFDBD01]MRSP Lite[/COLOR][/B]', '[B][COLOR FFFF69B4]Adăugat la TMDB Favorite[/COLOR][/B]', icon, 3000, False)
                xbmc.executebuiltin("Container.Refresh")
            except Exception as e:
                xbmcgui.Dialog().notification('Eroare', 'Nu s-a putut salva', xbmcgui.NOTIFICATION_ERROR)
            
        elif mode == 'remove':
            del_fav(url, silent=True)
            xbmc.executebuiltin("Container.Refresh")
            xbmcgui.Dialog().notification('[B][COLOR FFFDBD01]MRSP Lite[/COLOR][/B]', '[B][COLOR FFFF69B4]Sters din TMDB Favorite[/COLOR][/B]', icon, 3000, False)
            
    def openIMDb(self, params={}):
        listings = []
        from . import imdb as i
        get = params.get
        action = get('actions') or ''
        count = get('count') or '50'
        start = get('start') or '1'
        title_type = unquote(get('title_type')) or ''
        sorting = get('sorting') or ''
        ascending = get('ascending') or ''
        groups = get('groups') or ''
        base_start = get('base_start') or ''
        genres = unquote(get('genres')) or ''
        years = unquote(get('years')) or ''
        methods = {'actions': action,
                   'title_type': title_type,
                   'count': count,
                   'start': start,
                   'sorting': sorting,
                   'ascending': ascending,
                   'genres': genres,
                   'years': years,
                   'groups': groups,
                   'base_start': base_start}
        sort = [('Popularity', 'moviemeter'),
                ('Alphabetical', 'alpha'),
                ('User Rating', 'user_rating'),
                ('Number of Votes', 'num_votes'),
                ('US Box Office', 'boxoffice_gross_us'),
                ('Runtime', 'runtime'),
                ('Year', 'year'),
                ('Release Date', 'release_date')]
        asc = [('Ascendent', 'asc'),
               ('Descendent', 'desc')]
        
        genre_list = ['Action', 'Adventure', 'Animation', 'Comedy',
                      'Crime', 'Drama', 'Sci-Fi', 'Fantasy', 'Thriller',
                      'Family', 'Romance', 'Short', 'Mystery', 'Sport',
                      'Horror', 'War', 'History', 'Reality-TV', 'Western',
                      'Game-Show', 'Documentary', 'Music', 'Musical', 'Biography',
                      'News', 'Talk-Show', 'Film-Noir']
        
        if not action:
            # --- MENIU PRINCIPAL IMDb (Stilizat) ---
            methods['actions'] = 'list_genres'
            methods['base_start'] = 'genuri'
            listings.append(self.drawItem(title = '[B][COLOR white]Genuri[/COLOR][/B]',
                                          action = 'openIMDb',
                                          link = methods,
                                          image = i.thumb))
            methods['actions'] = 'search'
            methods['base_start'] = 'tipuri'
            methods['title_type'] = 'mini_series'
            listings.append(self.drawItem(title = '[B][COLOR white]Mini Serii[/COLOR][/B]',
                                          action = 'openIMDb',
                                          link = methods,
                                          image = i.thumb))
            methods['title_type'] = 'tv_series'
            listings.append(self.drawItem(title = '[B][COLOR white]Seriale[/COLOR][/B]',
                                          action = 'openIMDb',
                                          link = methods,
                                          image = i.thumb))
            methods['title_type'] = 'movie'
            listings.append(self.drawItem(title = '[B][COLOR white]Filme[/COLOR][/B]',
                                          action = 'openIMDb',
                                          link = methods,
                                          image = i.thumb))
            methods['title_type'] = 'video'
            listings.append(self.drawItem(title = '[B][COLOR white]Video[/COLOR][/B]',
                                          action = 'openIMDb',
                                          link = methods,
                                          image = i.thumb))
            methods['groups'] = 'top_100'
            methods['title_type'] = ''
            methods['base_start'] = ''
            listings.append(self.drawItem(title = '[B][COLOR white]Top 100[/COLOR][/B]',
                                          action = 'openIMDb',
                                          link = methods,
                                          image = i.thumb))
            methods['groups'] = 'top_250'
            listings.append(self.drawItem(title = '[B][COLOR white]Top 250[/COLOR][/B]',
                                          action = 'openIMDb',
                                          link = methods,
                                          image = i.thumb))
            methods['groups'] = 'top_1000'
            listings.append(self.drawItem(title = '[B][COLOR white]Top 1000[/COLOR][/B]',
                                          action = 'openIMDb',
                                          link = methods,
                                          image = i.thumb))
            
            # Fix pentru iconite
            xbmcplugin.setContent(int(sys.argv[1]), '')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
            return

        url = '%s/search/title/' % (i.base_url)
        url += '?count=%s' % (count)
        url += '&view=advanced'
        url += ('&groups=%s' % (groups)) if groups else ''
        url += ('&genres=%s' % (genres)) if genres else ''
        url += ('&release_date=%s' % (years)) if years else ''
        url += '&explore=title_type,genres'
        url += '&title_type=%s' % (title_type) if title_type else ''
        url += ('&sort=%s' % (sorting)) if sorting else ''
        url += (',%s' % (ascending)) if ascending else ''
        url += '&start=%s' % (start)

        if action == 'list_genres':
            methods['actions'] = 'search'
            for k in genre_list:
                methods['genres'] = k.lower()
                listings.append(self.drawItem(title = k,
                                          action = 'openIMDb',
                                          link = methods,
                                          image = i.thumb))
        if action == 'tipuri':
            items = i.get_types(url)
            methods['actions'] = 'search'
            for item in items:
                methods['title_type'] = item[0]
                listings.append(self.drawItem(title = '%s [COLOR lime]%s[/COLOR]' % (item[1], item[2]),
                                          action = 'openIMDb',
                                          link = methods,
                                          image = i.thumb))
        if action == 'genres':
            items = i.get_genres(url)
            methods['actions'] = 'search'
            for item in items:
                if genres and not item[0].lower() in genres:
                    methods['genres'] = '%s,%s' % (genres, item[0].lower())
                else:
                    methods['genres'] = item[0].lower()
                listings.append(self.drawItem(title = '%s [COLOR lime]%s[/COLOR]' % (item[0], item[1]),
                                          action = 'openIMDb',
                                          link = methods,
                                          image = i.thumb))
        if action == 'years':
            an = datetime.datetime.now().year
            methods['actions'] = 'search'
            while (an > 1929):
                methods['years'] = '%s-01-01,%s-12-31' % (str(an), str(an))
                listings.append(self.drawItem(title = str(an),
                                          action = 'openIMDb',
                                          link = methods,
                                          image = i.thumb))
                an -= 1
        if action == 'search':
            if not sorting:
                for sort_name, sort_method in sort:
                    methods['sorting'] = sort_method
                    listings.append(self.drawItem(title = sort_name,
                                          action = 'openIMDb',
                                          link = methods,
                                          image = i.thumb))
            if (not ascending) and sorting:
                for asc_name, asc_method in asc:
                    methods['ascending'] = asc_method
                    listings.append(self.drawItem(title = asc_name,
                                          action = 'openIMDb',
                                          link = methods,
                                          image = i.thumb))
            if sorting and ascending:
                if base_start == 'tipuri':
                    methods['actions'] = 'genres'
                    listings.append(self.drawItem(title = '[COLOR lime]Pe Genuri[/COLOR]',
                                          action = 'openIMDb',
                                          link = methods,
                                          image = i.thumb))
                if base_start == 'genuri':
                    methods['actions'] = 'tipuri'
                    listings.append(self.drawItem(title = '[COLOR lime]Pe tipuri[/COLOR]',
                                          action = 'openIMDb',
                                          link = methods,
                                          image = i.thumb))
                methods['actions'] = 'years'
                listings.append(self.drawItem(title = '[COLOR lime]Pe ani[/COLOR]',
                                        action = 'openIMDb',
                                        link = methods,
                                        image = i.thumb))
                items = i.get_list(url)
                for item in items:
                    cm = []
                    info = item
                    title = info.get('Title')
                    poster = info.get('Poster')
                    imdb = info.get('IMDBNumber')
                    cm.append(('Caută Variante', 'Container.Update(%s?action=searchSites&modalitate=edit&query=%s&Stype=%s)' % (sys.argv[0], quote(title), self.sstype)))
                    listings.append(self.drawItem(title = title,
                                          action = 'getMeta',
                                          link = {'getMeta': 'IMDb', 'imdb': imdb, 'nume': quote(title), 'info':info},
                                          image = poster,
                                          isFolder = 'False',
                                          contextMenu = cm))
                methods['actions'] = action
                methods['start'] = str(int(start) + 50)
                listings.append(self.drawItem(title = 'Next',
                                          action = 'openIMDb',
                                          link = methods,
                                          image = i.nextimage))
        
        xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
        xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
    
    def openCinemagia(self, params={}):
        listings = []
        from . import cinemagia as c
        get = params.get
        meniu = unquote(get('meniu'))
        url = unquote(get('url'))
        
        # Definim explicit imaginea corecta folosind variabila globala 'media'
        c_thumb = os.path.join(media, 'cinemagia.png')

        if not get('meniu'):
            listings.append(self.drawItem(title = '[B][COLOR lightskyblue]Liste utilizatori[/COLOR][/B]',
                                      action = 'openCinemagia',
                                      link = {'meniu': 'liste', 'url': '%s/liste/filme/?pn=1' % c.base_url},
                                      image = c_thumb))
            listings.append(self.drawItem(title = '[B][COLOR lightskyblue]Filme[/COLOR][/B]',
                                      action = 'openCinemagia',
                                      link = {'meniu': 'all', 'url': '%s/filme/?pn=1' % c.base_url},
                                      image = c_thumb))
            listings.append(self.drawItem(title = '[B][COLOR lightskyblue]Seriale[/COLOR][/B]',
                                      action = 'openCinemagia',
                                      link = {'meniu': 'all', 'url': '%s/seriale-tv/?pn=1' % c.base_url},
                                      image = c_thumb))
            listings.append(self.drawItem(title = '[B][COLOR lightskyblue]Filme după țări[/COLOR][/B]',
                                      action = 'openCinemagia',
                                      link = {'meniu': 'tari', 'url': '%s/filme/?pn=1' % c.base_url},
                                      image = c_thumb))
            listings.append(self.drawItem(title = '[B][COLOR lightskyblue]Filme după gen[/COLOR][/B]',
                                      action = 'openCinemagia',
                                      link = {'meniu': 'gen', 'url': '%s/filme/?pn=1' % c.base_url},
                                      image = c_thumb))
            listings.append(self.drawItem(title = '[B][COLOR lightskyblue]Filme după ani[/COLOR][/B]',
                                      action = 'openCinemagia',
                                      link = {'meniu': 'ani', 'url': '%s/filme/?pn=1' % c.base_url},
                                      image = c_thumb))
            listings.append(self.drawItem(title = '[B][COLOR lightskyblue]Seriale după țări[/COLOR][/B]',
                                      action = 'openCinemagia',
                                      link = {'meniu': 'tari', 'url': '%s/seriale-tv/?pn=1' % c.base_url},
                                      image = c_thumb))
            listings.append(self.drawItem(title = '[B][COLOR lightskyblue]Seriale după gen[/COLOR][/B]',
                                      action = 'openCinemagia',
                                      link = {'meniu': 'gen', 'url': '%s/seriale-tv/?pn=1' % c.base_url},
                                      image = c_thumb))
            listings.append(self.drawItem(title = '[B][COLOR lightskyblue]Seriale după ani[/COLOR][/B]',
                                      action = 'openCinemagia',
                                      link = {'meniu': 'ani', 'url': '%s/seriale-tv/?pn=1' % c.base_url},
                                      image = c_thumb))
            
            # Fix iconite
            xbmcplugin.setContent(int(sys.argv[1]), '')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
            return

        if meniu == 'liste':
            listdirs = c.getliste(url)
            for order, imagine, link, nume, info in listdirs:
                listings.append(self.drawItem(title = nume,
                                      action = 'openCinemagia',
                                      link = {'meniu': 'listliste', 'info': info, 'url': link},
                                      image = imagine))
            if '/?pn=' in url:
                new = re.compile(r'\?pn=(\d+)').findall(url)
                nexturl = re.sub(r'\?pn=(\d+)', '?pn=' + str(int(new[0]) + 1), url)
                listings.append(self.drawItem(title = 'Next',
                                      action = 'openCinemagia',
                                      link = {'meniu': meniu, 'url': nexturl},
                                      image = c.nextimage))
        
        elif meniu == 'listliste':
            listmedia = c.listmovies(url, 'liste')
            # AM SCHIMBAT NUMELE VARIABILEI DIN 'media' IN 'video_item' PENTRU A EVITA CONFLICTUL
            for video_item in listmedia:
                cm = []
                getm = video_item.get
                cm.append(('Caută Variante', 'Container.Update(%s?action=searchSites&modalitate=edit&query=%s&Stype=%s)' % (sys.argv[0], quote(getm('info').get('Title')), self.sstype)))
                
                if getm('info').get('IMDBNumber'): self.getMetacm(url, getm('info').get('Title'), cm, getm('info').get('IMDBNumber'))
                else: self.getMetacm(url, getm('info').get('Title'), cm)
                if self.youtube == '1':
                    cm.append(('Caută în Youtube', 'RunPlugin(%s?action=YoutubeSearch&url=%s)' % (sys.argv[0], quote(getm('info').get('Title')))))
                
                # TMDB Favorites Cinemagia
                imdb_id = getm('info').get('imdb_id') or getm('info').get('IMDBNumber')
                if imdb_id:
                    unique_url = 'tmdb_movie_%s' % imdb_id
                    site_type = 'tmdb_fav_movie'
                    if get_fav(unique_url):
                        cm.append(('[B][COLOR FFFF69B4]Șterge din TMDB Favorite[/COLOR][/B]', 'RunPlugin(%s?action=tmdb_fav&mode=remove&url=%s&title=%s)' % (sys.argv[0], quote(unique_url), quote(getm('info').get('Title')))))
                    else:
                        cm.append(('[B][COLOR FFFF69B4]Adaugă la TMDB Favorite[/COLOR][/B]', 'RunPlugin(%s?action=tmdb_fav&mode=add&url=%s&title=%s&site=%s&info=%s)' % (sys.argv[0], quote(unique_url), quote(getm('info').get('Title')), site_type, quote(str(getm('info'))))))

                # === MODIFICARE ANGELITTO: Pregatire parametri cu ID-uri ===
                search_params = {'searchSites': 'cuvant',
                                'cuvant': getm('info').get('Title'),
                                'info': getm('info')}
                
                # Adaugam explicit ID-urile ca parametri separati pentru siguranta
                if getm('info').get('imdb_id'): search_params['imdb_id'] = getm('info')['imdb_id']
                if getm('info').get('IMDBNumber'): search_params['imdb_id'] = getm('info')['IMDBNumber']
                # ==========================================================
                
                listings.append(self.drawItem(title = getm('label'),
                                      action = 'searchSites',
                                      link = {'searchSites': 'cuvant',
                                              'cuvant': getm('info').get('Title'),
                                              'info': getm('info')},
                                      image = getm('poster'),
                                      contextMenu = cm))
        
        elif meniu == 'tari' or meniu == 'gen' or meniu == 'ani':
            listtari = c.gettari(url, meniu)
            for number, legatura, nume in listtari:
                dats = {'meniu': 'sortare', 'url': legatura}
                if meniu == 'tari': dats.update({'tari': nume})
                else: dats.update({'genuri': nume})
                listings.append(self.drawItem(title = nume,
                                      action = 'openCinemagia',
                                      link = dats,
                                      image = c_thumb))
            # Fix iconite pentru submeniuri
            xbmcplugin.setContent(int(sys.argv[1]), '')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
            return

        elif meniu == 'tarigen' or meniu == 'gentari':
            listtari = c.gettari(url, 'tari' if meniu == 'tarigen' else 'gen')
            for number, legatura, nume in listtari:
                listings.append(self.drawItem(title = nume,
                                      action = 'openCinemagia',
                                      link = {'meniu': 'listtari', 'url': legatura, 'info': {}},
                                      image = c_thumb))
            # Fix iconite
            xbmcplugin.setContent(int(sys.argv[1]), '')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
            return

        elif meniu == 'sortare':
            sort = [('', 'Relevanță'),
                    ('asc', 'Popularitate'),
                    ('an', 'An'),
                    ('nota', 'Nota Cinemagia'),
                    ('nota_im', 'Nota IMDb'),
                    ('voturi', 'Voturi'),
                    ('pareri', 'Păreri')]
            for sortlink, sortnume in sort:
                dats = {'meniu': 'listtari', 'url': '%s%s/' % (url,sortlink) if sortlink else url, 'info': {}}
                if get('tari'): dats.update({'tari': unquote(get('tari'))})
                if get('genuri'): dats.update({'genuri': unquote(get('genuri'))})
                listings.append(self.drawItem(title = sortnume,
                                      action = 'openCinemagia',
                                      link = dats,
                                      image = c_thumb))
            # Fix iconite
            xbmcplugin.setContent(int(sys.argv[1]), '')
            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
            return

        elif meniu == 'listtari':
            listmedia = c.listmovies(url, 'filme')
            if get('tari'):
                nume = unquote(get('tari'))
                listings.append(self.drawItem(title = '[COLOR lime]Genuri din %s[/COLOR]' % nume,
                                      action = 'openCinemagia',
                                      link = {'meniu': 'gentari', 'url': url},
                                      image = c_thumb))
            if get('genuri'):
                nume = unquote(get('genuri'))
                listings.append(self.drawItem(title = '[COLOR lime]%s pe țări[/COLOR]' % nume,
                                      action = 'openCinemagia',
                                      link = {'meniu': 'tarigen', 'url': url},
                                      image = c_thumb))
            # AM SCHIMBAT NUMELE VARIABILEI DIN 'media' IN 'video_item'
            for video_item in listmedia:
                cm = []
                getm = video_item.get
                cm.append(('Caută Variante', 'Container.Update(%s?action=searchSites&modalitate=edit&query=%s&Stype=%s)' % (sys.argv[0], quote(getm('info').get('Title')), self.sstype)))
                
                if getm('info').get('IMDBNumber'): self.getMetacm(url, getm('info').get('Title'), cm, getm('info').get('IMDBNumber'))
                else: self.getMetacm(url, getm('info').get('Title'), cm)
                if self.youtube == '1':
                    cm.append(('Caută în Youtube', 'RunPlugin(%s?action=YoutubeSearch&url=%s)' % (sys.argv[0], quote(getm('info').get('Title')))))
                    
                # TMDB Favorites Cinemagia
                imdb_id = getm('info').get('imdb_id') or getm('info').get('IMDBNumber')
                if imdb_id and getm('info'):
                    unique_url = 'tmdb_movie_%s' % imdb_id
                    site_type = 'tmdb_fav_movie'
                    if get_fav(unique_url):
                        cm.append(('[B][COLOR FFFF69B4]Șterge din TMDB Favorite[/COLOR][/B]', 'RunPlugin(%s?action=tmdb_fav&mode=remove&url=%s&title=%s)' % (sys.argv[0], quote(unique_url), quote(getm('info').get('Title')))))
                    else:
                        cm.append(('[B][COLOR FFFF69B4]Adaugă la TMDB Favorite[/COLOR][/B]', 'RunPlugin(%s?action=tmdb_fav&mode=add&url=%s&title=%s&site=%s&info=%s)' % (sys.argv[0], quote(unique_url), quote(getm('info').get('Title')), site_type, quote(str(getm('info'))))))
                
                if getm('label') == 'Next' and not getm('info'):
                    if '/?&pn=' in url:
                        new = re.compile(r'\&pn=(\d+)').findall(url)
                        nexturl = re.sub(r'\&pn=(\d+)', '&pn=' + str(int(new[0]) + 1), url)
                    else: 
                        nexturl = url + '?&pn=2'
                    
                    # === MODIFICARE ANGELITTO: Pregatire parametri cu ID-uri ===
                    search_params = {'searchSites': 'cuvant',
                                    'cuvant': getm('info').get('Title'),
                                    'info': getm('info')}
                    
                    if getm('info').get('imdb_id'): search_params['imdb_id'] = getm('info')['imdb_id']
                    if getm('info').get('IMDBNumber'): search_params['imdb_id'] = getm('info')['IMDBNumber']
                    # ==========================================================
                    
                    listings.append(self.drawItem(title = 'Next',
                                    action = 'openCinemagia',
                                    link = {'meniu': meniu, 'url': nexturl},
                                    image = c.nextimage))
                else:
                    listings.append(self.drawItem(title = getm('label'),
                                    action = 'searchSites',
                                    link = {'searchSites': 'cuvant',
                                            'cuvant': getm('info').get('Title'),
                                            'info': getm('info')},
                                    image = getm('poster'),
                                    contextMenu = cm))
        elif meniu == 'all':
            listmedia = c.listmovies(url, 'filme')
            # AM SCHIMBAT NUMELE VARIABILEI DIN 'media' IN 'video_item'
            for video_item in listmedia:
                cm = []
                getm = video_item.get
                cm.append(('Caută Variante', 'Container.Update(%s?action=searchSites&modalitate=edit&query=%s&Stype=%s)' % (sys.argv[0], quote(getm('info').get('Title')), self.sstype)))
                
                if getm('info').get('IMDBNumber'): self.getMetacm(url, getm('info').get('Title'), cm, getm('info').get('IMDBNumber'))
                else: self.getMetacm(url, getm('info').get('Title'), cm)
                if self.youtube == '1':
                    cm.append(('Caută în Youtube', 'RunPlugin(%s?action=YoutubeSearch&url=%s)' % (sys.argv[0], quote(getm('info').get('Title')))))
                    
                # TMDB Favorites Cinemagia
                imdb_id = getm('info').get('imdb_id') or getm('info').get('IMDBNumber')
                if imdb_id and getm('info'):
                    unique_url = 'tmdb_movie_%s' % imdb_id
                    site_type = 'tmdb_fav_movie'
                    if get_fav(unique_url):
                        cm.append(('[B][COLOR FFFF69B4]Șterge din TMDB Favorite[/COLOR][/B]', 'RunPlugin(%s?action=tmdb_fav&mode=remove&url=%s&title=%s)' % (sys.argv[0], quote(unique_url), quote(getm('info').get('Title')))))
                    else:
                        cm.append(('[B][COLOR FFFF69B4]Adaugă la TMDB Favorite[/COLOR][/B]', 'RunPlugin(%s?action=tmdb_fav&mode=add&url=%s&title=%s&site=%s&info=%s)' % (sys.argv[0], quote(unique_url), quote(getm('info').get('Title')), site_type, quote(str(getm('info'))))))
                
                if getm('label') == 'Next' and not getm('info'):
                    if '/?&pn=' in url:
                        new = re.compile(r'\&pn=(\d+)').findall(url)
                        nexturl = re.sub(r'\&pn=(\d+)', '&pn=' + str(int(new[0]) + 1), url)
                    else: 
                        nexturl = url + '?&pn=2'
                    
                    # === MODIFICARE ANGELITTO: Pregatire parametri cu ID-uri ===
                    search_params = {'searchSites': 'cuvant',
                                    'cuvant': getm('info').get('Title'),
                                    'info': getm('info')}
                    
                    if getm('info').get('imdb_id'): search_params['imdb_id'] = getm('info')['imdb_id']
                    if getm('info').get('IMDBNumber'): search_params['imdb_id'] = getm('info')['IMDBNumber']
                    # ==========================================================
                    
                    listings.append(self.drawItem(title = 'Next',
                                    action = 'openCinemagia',
                                    link = {'meniu': meniu, 'url': nexturl},
                                    image = c.nextimage))
                else:
                    listings.append(self.drawItem(title = getm('label'),
                                    action = 'searchSites',
                                    link = {'searchSites': 'cuvant',
                                            'cuvant': getm('info').get('Title'),
                                            'info': getm('info')},
                                    image = getm('poster'),
                                    contextMenu = cm))
        
        xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
        xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
    
    def setTorrent(self, params={}):
        get = params.get
        action = get('setTorrent')
        site = get('site')
        valoare = get('value')
        if action:
            secondaction = '%sseedtransmission' % site if action == 'seedmrsp' else '%sseedmrsp' % site
            actiune = '%s%s' % (site, action)
            if not getSettingAsBool(secondaction):
                __settings__.setSetting(actiune, value=valoare)
                showMessage('Succes', 'Operatiune realizată cu succes', forced=True)
            else: 
                showMessage('Interzis!', 'E deja activat seed cu %s' % ('MRSP' if action == 'seedtransmission' else 'Transmission'), forced=True)
            xbmc.executebuiltin("Container.Refresh")
    
    def disableSite(self, params={}):
        get = params.get
        action = get('disableSite')
        nume = get('nume')
        site = get('site')
        if not nume: nume = site
        if not site: site = nume
        if action == 'disable':
            __settings__.setSetting(id=nume, value='false')
            xbmc.executebuiltin("Container.Refresh")
        elif action == 'enable' or action == 'check':
            enable = True
            if action == 'check':
                dialog = xbmcgui.Dialog()
                ret = dialog.yesno(self.__scriptname__, '%s este dezactivat,\nVrei sa îl activezi?' % nume, yeslabel='Da', nolabel='Nu' )
                if ret == 1:
                    #self.disableSite({'disableSite': 'enable', 'site': site})
                    enable = True
                else: enable = False
            elif action == 'enable': 
                enable == True
            if enable:
                acces = '1'
                parola = __settings__.getSetting('parolasite')
                if parola and not parola == '0':
                    dialog = xbmcgui.Dialog()
                    d = dialog.input('Parola', type=xbmcgui.INPUT_NUMERIC)
                    if d == __settings__.getSetting('parolasite'): acces = '1'
                    else: acces = None
                if acces:
                    __settings__.setSetting(id=site, value='true')
                    #os.rename(os.path.join(self.disabled,'%s.py' % nume), os.path.join(self.scrapers,'%s.py' % nume))
                    xbmc.executebuiltin("Container.Refresh")
                else: ret = dialog.ok(self.__scriptname__, 'Ai introdus parola greșită')
        #elif action == 'check':
            
            #xbmc.executebuiltin('Notification(%s, "%s dezactivat")' % (self.__scriptname__, nume))
            
    
    def openMenu(self, params={}):
        listings = []
        get = params.get
        site = get('site')
        # MODIFICARE: Eliminat verificarea streams. Luam direct din torrents.
        imp = getattr(torrents, site)
        menu = imp().menu
        if menu:
            for name, url, switch, image in menu:
                params = {'site': site, 'link': url, 'switch': switch }
                listings.append(self.drawItem(title = name,
                                          action = 'OpenSite',
                                          link = params,
                                          image = image))
        xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
        xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
        
    def getCats(self, params={}):
        listings = []
        categorii = {'Actiune': ['actiune', 'action', 'acţiune', 'acțiune'],
                 'Adulti': ['adult +18', 'erotic', 'erotice'],
                 'Aventura': ['aventura', 'aventuri', 'adventure', 'aventură'],
                 'Animatie': ['animatie', 'animation', 'animaţie', 'animație'],
                 'Biografic': ['biografie', 'biografic', 'biography'],
                 'Comedie': ['comedie', 'comedy'],
                 'Craciun': ['craciun', 'christmas'],
                 'Crima': ['crima', 'crime', 'crimă'],
                 'Dublat': ['dublate', 'dublat'],
                 'Drama': ['drama', 'dramă'],
                 'Familie': ['familie', 'family'],
                 'fara subtitrare': ['fara sub', 'fara subtitrare'],
                 'Film noir': ['film-noir', 'film noir'],
                 'Horror': ['horror', 'groaza', 'groază'],
                 'Istoric' : ['istoric', 'istorice', 'istorie', 'history'],
                 'Muzical': ['musical', 'muzical', 'muzicale', 'muzica (musical)', 'music'],
                 'Mister': ['mister', 'mystery'],
                 'Mitologic': ['mitologic', 'mythological'],
                 'Psihologic': ['psihologice', 'psihologic', 'psychological'],
                 'Reality': ['reality', 'reality-tv'],
                 'Sci-Fi': ['sci-fi', 'science – fiction (sf)', 'sf', 's-f', 'sci-fi &amp; fantasy', 'science fiction (sf)'],
                 'Romantic': ['romantic', 'romantice', 'romance'],
                 'Documentar': ['documentar', 'documentare', 'documentary'],
                 'Fantezie': ['fantastic', 'fantezie', 'fantasy'],
                 'Seriale': ['seriale', 'seriale online', 'tv show'],
                 'Romanesc': ['romanesti', 'romanesc', 'filme româneşti'],
                 'Thriller': ['thriller', 'suspans'],
                 'Razboi' : ['war', 'razboi', 'război']}
        cat_list = {}
        all_links = []
        # MODIFICARE: Folosim doar __alltr__ (torenti activi)
        result = thread_me(__alltr__, params, 'categorii')
        try: resultitems = result.iteritems()
        except: resultitems = result.items()
        for key, value in resultitems:
            all_links.extend(value)
        for cat in all_links:
            for j in categorii:
                for k in categorii.get(j):
                    if cat[0].lower() == k:
                        cat[0] = j
            if cat[0].lower() in cat_list:
                cat_list[cat[0].lower()].append(cat)
            else:
                cat_list[cat[0].lower()] = []
                cat_list[cat[0].lower()].append(cat)
        for nume in sorted(cat_list):
            cat_plots = []
            for cat_plot in cat_list[nume]:
                # MODIFICARE: Eliminat verificarea streams
                if cat_plot[2].get('site') in torrents.torrentsites:
                    cat_plots.append(torrents.torrnames.get(cat_plot[2].get('site')).get('nume'))
            params = {'categorie': quote(json.dumps(cat_list[nume])), 'info': {'Plot': 'Categorie găsită pe: \n%s' % (", ".join(cat_plots))}}
            listings.append(self.drawItem(title = nume.capitalize(),
                                    action = 'openCat',
                                    link = params,
                                    image = cat_icon))
        xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
        xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
    
    def openCat(self, params={}):
        listings = []
        threads = []
        all_links = []
        nextlink = []
        parms = {}
        get = params.get
        if get('categorie'):
            categorie = json.loads(unquote(get('categorie')))
            for nume, action, pars, imagine, cm in categorie:
                threads.append(pars.get('site'))
                parms[pars.get('site')] = pars
            result = thread_me(threads, parms, 'categorie')
            try: resultitems = result.iteritems()
            except: resultitems = result.items()
            for key, value in resultitems:
                all_links.extend(value)
            for nume, action, params, imagine, cm in sorted(all_links, key=lambda x: re.sub(r'\[.*?\].*?\[.*?\]', '', x[0]).lstrip(' ')):
                if nume == 'Next':
                    nextlink.append([nume, 'OpenSite', params, imagine, cm])
                else:
                    # MODIFICARE: Eliminat logica streams
                    if params.get('site') in torrents.torrentsites:
                        site = torrents.torrnames.get(params.get('site')).get('nume')
                        listings.append(self.drawItem(title = '[COLOR red]%s:[/COLOR] %s' % (site, nume),
                                        action = action,
                                        link = params,
                                        image = imagine,
                                        contextMenu = cm))
            if len(nextlink) > 0:
                listings.append(self.drawItem(title = 'Next',
                                    action = 'openCat',
                                    link = {'categorie': quote(json.dumps(nextlink))},
                                    image = next_icon))
        xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
        xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
        
    def getMeta(self, params={}):
        # ===== ÎNCEPUTUL MODIFICĂRII FINALE: Funcția a fost făcută mai robustă. =====
        # Acum, dacă un ID IMDb nu este găsit, funcția va căuta pe TMDb direct după numele torrentului,
        # în loc să afișeze o eroare. Acest lucru asigură funcționalitate maximă.
        
        metadata = params.get('getMeta')
        import unicodedata
        import codecs
        from resources.lib import PTN
        nameorig = re.sub(r'\[COLOR.+?\].+?\[/COLOR\]|\[.*?\]', '', unquote(params.get('nume')))
        parsed = PTN.parse(nameorig.strip())
        nume = parsed.get('title') or nameorig.strip()
        an = parsed.get('year') or ''
        imdb = params.get('imdb') or ''
        sezon = parsed.get('season') or ''
        
        if params.get('modalitate') == 'edit':
            getquery = nume
            if getquery:
                try:
                    if sezon:
                        getquery = '%s S%02d' % (getquery, int(sezon))
                except: pass
            keyboard = xbmc.Keyboard(getquery)
            keyboard.doModal()
            if (keyboard.isConfirmed() == False): return
            keyword = keyboard.getText()
            if len(keyword) == 0: return
            else: nume = keyword

        if metadata == "IMDb":
            try:
                tmdb_id = None
                media_type = None

                # Calea 1: Avem ID IMDb. Căutăm direct folosind ID-ul (cea mai precisă metodă).
                if imdb:
                    log('[MRSP-META] Preluare date de pe TMDb folosind IMDb ID: %s' % imdb)
                    find_url = 'https://api.themoviedb.org/3/find/%s?api_key=%s&language=ro-RO&external_source=imdb_id' % (imdb, tmdb_key())
                    find_data = fetchData(find_url, rtype='json')
                    
                    if find_data.get('movie_results'):
                        tmdb_id = find_data['movie_results'][0]['id']
                        media_type = 'movie'
                        log('[MRSP-META] Găsit ca film pe TMDb (via IMDb ID). ID: %s' % tmdb_id)
                    elif find_data.get('tv_results'):
                        tmdb_id = find_data['tv_results'][0]['id']
                        media_type = 'tv'
                        log('[MRSP-META] Găsit ca serial pe TMDb (via IMDb ID). ID: %s' % tmdb_id)
                
                # Calea 2: NU avem ID IMDb. Căutăm pe TMDb după numele torrentului.
                else:
                    log('[MRSP-META] IMDb ID lipsă. Se încearcă căutarea pe TMDb după nume: "%s"' % nume)
                    search_title = nume
                    search_year = an

                    # Încercăm mai întâi să căutăm ca film
                    search_url = 'https://api.themoviedb.org/3/search/movie?api_key=%s&query=%s' % (tmdb_key(), quote(search_title))
                    if search_year: search_url += '&year=%s' % search_year
                    search_data = fetchData(search_url, rtype='json')

                    if search_data and search_data.get('results'):
                        tmdb_id = search_data['results'][0]['id']
                        media_type = 'movie'
                        log('[MRSP-META] Găsit ca film pe TMDb prin căutare după nume. ID: %s' % tmdb_id)
                    else:
                        # Dacă nu găsim film, încercăm ca serial
                        search_url = 'https://api.themoviedb.org/3/search/tv?api_key=%s&query=%s' % (tmdb_key(), quote(search_title))
                        if search_year: search_url += '&first_air_date_year=%s' % search_year
                        search_data = fetchData(search_url, rtype='json')
                        if search_data and search_data.get('results'):
                            tmdb_id = search_data['results'][0]['id']
                            media_type = 'tv'
                            log('[MRSP-META] Găsit ca serial pe TMDb prin căutare după nume. ID: %s' % tmdb_id)

                # Dacă niciuna dintre metode nu a găsit un rezultat, afișăm eroare și ieșim.
                if not tmdb_id:
                    showMessage("Eroare", "Filmul/Serialul nu a fost găsit pe TMDb.", forced=True)
                    return

                # De aici, logica este comună: preluăm detaliile folosind ID-ul TMDb găsit.
                details_url = 'https://api.themoviedb.org/3/%s/%s?api_key=%s&language=ro-RO&append_to_response=credits,videos' % (media_type, tmdb_id, tmdb_key())
                tmdb_data = fetchData(details_url, rtype='json')

                if not tmdb_data:
                    showMessage("Eroare", "Nu s-au putut prelua detaliile de pe TMDb.", forced=True)
                    return
                
                # "Traducem" datele din formatul TMDb în formatul pe care îl așteaptă fereastra video_info.xml
                cast_list = ['%s [COLOR lime]as %s[/COLOR]' % (a.get('name'), a.get('character')) if a.get('character') else a.get('name') for a in tmdb_data.get('credits', {}).get('cast', [])[:15]]
                directors = ", ".join([c.get('name') for c in tmdb_data.get('credits', {}).get('crew', []) if c.get('job') == 'Director'])
                writers = ", ".join(list(set([c.get('name') for c in tmdb_data.get('credits', {}).get('crew', []) if c.get('job') in ['Writer', 'Screenplay', 'Story']])))
                
                trailer = ''
                for video in tmdb_data.get('videos', {}).get('results', []):
                    if video.get('site') == 'YouTube' and video.get('type') == 'Trailer':
                        trailer = 'https://www.youtube.com/watch?v=%s' % video.get('key')
                        break
                
                imdb_style_meta = {
                    'poster_path': 'https://image.tmdb.org/t/p/w500%s' % tmdb_data.get('poster_path') if tmdb_data.get('poster_path') else '',
                    'backdrop_path': 'https://image.tmdb.org/t/p/w780%s' % tmdb_data.get('backdrop_path') if tmdb_data.get('backdrop_path') else '',
                    'Title': tmdb_data.get('title') or tmdb_data.get('name'),
                    'original_title': tmdb_data.get('original_title') or tmdb_data.get('original_name'),
                    'Country': ", ".join([c.get('name') for c in tmdb_data.get('production_countries', [])]),
                    'castandchar': ", ".join(cast_list),
                    'Genre': ", ".join([g.get('name') for g in tmdb_data.get('genres', [])]),
                    'Company': ", ".join([p.get('name') for p in tmdb_data.get('production_companies', [])]),
                    'overview': tmdb_data.get('overview', ''),
                    'Language': ", ".join([l.get('english_name') for l in tmdb_data.get('spoken_languages', [])]),
                    'IMdb Rating': ('%s din %s voturi' % (tmdb_data.get('vote_average'), tmdb_data.get('vote_count'))) if tmdb_data.get('vote_average') else '',
                    'Released': tmdb_data.get('release_date') or tmdb_data.get('first_air_date'),
                    'Tagline': tmdb_data.get('tagline', ''),
                    'Writer': writers,
                    'Director': directors,
                    'Runtime': str(datetime.timedelta(minutes=tmdb_data.get('runtime') or (tmdb_data.get('episode_run_time') or [0])[0])),
                    'Trailer': trailer,
                    'Seasons': str(tmdb_data.get('number_of_seasons', '')),
                    'Total aired': 'Total: %s episoade' % str(tmdb_data.get('number_of_episodes', '')) if 'number_of_episodes' in tmdb_data else '',
                    'imdb': imdb
                }
                
                # Deschidem fereastra și îi trimitem direct datele "traduse"
                from resources.lib.windows.video_info import VideoInfoXML
                transPath = xbmcvfs.translatePath if py3 else xbmc.translatePath
                try: addonpath = transPath(ROOT.decode('utf-8'))
                except: addonpath = transPath(ROOT)
                
                window = VideoInfoXML('video_info.xml', addonpath, 'Default', meta=imdb_style_meta, nameorig=nameorig, imdb=imdb)
                action, code = window.run()
                del window

                if action == 'search_name':
                    xbmc.executebuiltin('Container.Update(%s?action=searchSites&modalitate=edit&query=%s)' % (sys.argv[0], code))

            except Exception as e:
                log('Eroare critică în getMeta (TMDb): %s' % str(e))
                import traceback
                log(traceback.format_exc())
                showMessage("Eroare TMDb", "Nu s-au putut prelua datele. Verificați log-ul.", forced=True)

        elif metadata == "TMdb":
            jdef = {}
            results_number = 1
            if not imdb:
                regex = r'S\d+E\d+|ep[. ]+\d+|sezon|\d+\s+x\s+\d+'
                t = nume
                if ('serial' in nume.lower()) or re.search(regex, nume, flags=re.IGNORECASE) or sezon:
                    jsonpage = fetchData('https://api.themoviedb.org/3/search/tv?api_key=%s&query=%s&page=1&%s' % (tmdb_key(), quote(nume), (('first_air_date_year=' + str(an)) if an else '')))
                    jdef = json.loads(jsonpage)
                    if jdef.get('total_results') == 0:
                        jsonpage = fetchData('https://api.themoviedb.org/3/search/tv?api_key=%s&query=%s&page=1&' % (tmdb_key(), quote(nume)))
                        jdef = json.loads(jsonpage)
                    jdef['gen'] = 'serial'
                else:
                    try:
                        g = re.split(r'\d{4}|film|HD|online[\s]+gratis',nume,1)[0]
                        if not g: g = re.split('film|HD',nume,1)[0]
                        t = g
                    except: pass
                    if an:
                        jdef = fetchData('http://api.themoviedb.org/3/search/movie?api_key=%s&query=%s&year=%s' % (tmdb_key(), quote(t), an), rtype='json')
                    else:
                        jdef = fetchData('http://api.themoviedb.org/3/search/movie?api_key=%s&query=%s' % (tmdb_key(), quote(t)), rtype='json')
                    if jdef.get('total_results') == 0:
                        jdef = fetchData('http://api.themoviedb.org/3/search/movie?api_key=%s&query=%s' % (tmdb_key(), quote(nameorig)), rtype='json')
                        if jdef.get('total_results') == 0:
                            jdef = fetchData('https://api.themoviedb.org/3/search/tv?api_key=%s&query=%s&page=1&%s' % (tmdb_key(), quote(t), (('first_air_date_year=' + str(an)) if an else '')), rtype='json')
                            jdef['gen'] = 'serial'
                results_number = jdef.get('total_results') or 0
            else:
                jdef = json.loads(fetchData('https://api.themoviedb.org/3/movie/%s?append_to_response=trailers,credits&api_key=%s' % (imdb, tmdb_key())))
                if str(jdef.get('status_code')) == '34':
                    try:
                        jdef = json.loads(fetchData('https://api.themoviedb.org/3/find/%s?api_key=%s&language=en-US&external_source=imdb_id' % (imdb, tmdb_key()))).get('tv_results')[0]
                    except: pass
            if int(results_number) > 0:
                if jdef.get('results') and len(jdef.get('results')) > 1:
                    dialog = xbmcgui.Dialog()
                    sel = dialog.select("Mai multe disponibile", ['%s - %s' % ((item.get('name') or item.get('title')), (item.get('release_date') or item.get('first_air_date'))) for item in jdef.get('results')])
                else: sel = 0
                if sel >= 0:
                    if jdef.get('gen') == 'serial':
                        jdef = json.loads(fetchData('https://api.themoviedb.org/3/tv/%s?append_to_response=trailers,credits&api_key=%s' % (jdef.get('results')[sel].get('id'), tmdb_key())))
                        jdef['gen'] = 'serial'
                    else:
                        try:
                            jdef = json.loads(fetchData('https://api.themoviedb.org/3/movie/%s?append_to_response=trailers,credits&api_key=%s' % (jdef.get('results')[sel].get('id'), tmdb_key())))
                        except: pass
            if jdef:
                from . import metatmdb as meta
                disp = meta.window()
                disp.get_n(nameorig,jdef)
                disp.doModal()
                del disp                
        
    def getMetacm(self, url, nume, cm, imdb=None):
        metadata = __settings__.getSetting('metadata')
        try:
            if metadata == 'Ambele':
                cm.append(self.CM('getMeta', 'IMDb', url=url, nume=nume, imdb=imdb))
                cm.append(self.CM('getMeta', 'TMdb', url=url, nume=nume, imdb=imdb))
            else: cm.append(self.CM('getMeta', metadata, url=url, nume=nume, imdb=imdb))
        except BaseException as e: log(u"getMetacm ##Error: %s" % str(e))
    
    def OpenSite(self, params={}, handle=None, limit=None, all_links=[], new=None):
        listings = []
        all_links_new=[]
        get = params.get
        switch = get('switch')
        link = unquote(get('link'))
        nume = get('nume')
        site = get('site')
        torraction = get('torraction')
        info_str = unquote(get('info')) if get('info') else None
        
        kodi_context = {}
        kodi_dbtype = get('kodi_dbtype')
        if kodi_dbtype:
            kodi_context['kodi_dbtype'] = kodi_dbtype
            kodi_context['kodi_dbid'] = get('kodi_dbid')
            kodi_context['kodi_path'] = get('kodi_path')
        
        try:
            info_dict = eval(str(info_str)) if info_str else {}
        except:
            info_dict = {}

        if switch == 'play' or switch == 'playoutside' or switch == 'play_rd':
            # === Curățăm proprietățile din stream-ul anterior ===
            _hw = xbmcgui.Window(10000)
            for _p in ['TMDb_ID', 'tmdb_id', 'tmdb', 'VideoPlayer.TMDb', 'mrsp.tmdb_id',
                       'IMDb_ID', 'imdb_id', 'imdb', 'VideoPlayer.IMDb', 
                       'VideoPlayer.IMDBNumber', 'mrsp.imdb_id',
                       'mrsp_season', 'mrsp_episode', 
                       'VideoPlayer.Season', 'VideoPlayer.Episode']:
                _hw.clearProperty(_p)
            # ====================================================
            import time
            xbmcgui.Window(10000).setProperty('mrsp_active_playback', str(time.time()))
            
            dp = xbmcgui.DialogProgressBG()
            dp.create(self.__scriptname__, 'Starting...')
            clean_name = info_dict.get('Title') if info_dict else None

            # === FIX: TITLU CORECT PENTRU EPISOADE ÎN PLAYER ===
            _s_val = None
            _e_val = None
            _is_episode = False
            _show_title = ''
            _ep_name = ''
            _liz_title = clean_name or nume

            if info_dict:
                _s_val = info_dict.get('Season') or info_dict.get('season') or params.get('season')
                _e_val = info_dict.get('Episode') or info_dict.get('episode') or params.get('episode')

            if _s_val is not None and _e_val is not None:
                try:
                    _si = int(_s_val)
                    _ei = int(_e_val)
                    if _ei > 0:
                        _is_episode = True
                        _ep_code = 'S%02dE%02d' % (_si, _ei)
                        _show_title = (info_dict.get('TVShowTitle') or info_dict.get('tvshowtitle') or '')
                        _ep_name = (info_dict.get('EpisodeName') or info_dict.get('episode_name') or '')
                        
                        # Fallback: dacă Title NU e un nume de torrent, îl folosim ca nume de episod
                        if not _ep_name and clean_name:
                            if not re.search(r'(?i)(720p|1080p|2160p|4K|WEB[.\-]?DL|BluRay|HDRip|REMUX|BRRip|x264|x265|HEVC|\.\w{2,4}$)', str(clean_name)):
                                _ep_name = clean_name
                        
                        if _ep_name:
                            _liz_title = '%s - %s' % (_ep_code, _ep_name)
                        elif _show_title:
                            _liz_title = '%s %s' % (_show_title, _ep_code)
                        else:
                            _liz_title = _ep_code
                except:
                    pass
            # === SFÂRȘIT FIX ===

            liz = xbmcgui.ListItem(_liz_title)
            if info_dict:
                self._set_video_info_from_dict(liz, info_dict)
                
                # === FIX: FORȚĂM METADATA CORECTE PENTRU EPISOADE ===
                if _is_episode:
                    try:
                        video_tag = liz.getVideoInfoTag()
                        video_tag.setMediaType('episode')
                        if _show_title:
                            video_tag.setTvShowTitle(str(_show_title))
                        video_tag.setSeason(int(_s_val))
                        video_tag.setEpisode(int(_e_val))
                        if _ep_name:
                            video_tag.setTitle(str(_ep_name))
                        log('[MRSP-PLAY] Episod: %s -> %s' % (_show_title, _liz_title))
                    except Exception as _e:
                        log('[MRSP-PLAY] Eroare setare episod InfoTag: %s' % str(_e))
                # === SFÂRȘIT FIX ===
                
                poster = info_dict.get('Poster') or os.path.join(__settings__.getAddonInfo('path'), 'resources', 'media', 'video.png')
                art_dict = {'thumb': poster, 'poster': poster, 'fanart': info_dict.get('Fanart', '')}
                clearlogo = info_dict.get('ClearLogo') or info_dict.get('clearlogo')
                if clearlogo:
                    art_dict['clearlogo'] = clearlogo
                liz.setArt(art_dict)
            else: 
                liz.setInfo(type="Video", infoLabels={'Title':unquote(nume)})
            
            dp.update(50, message='Starting...')
            try:
                params.update({'info' : info_dict})
                if kodi_context:
                    params.update(kodi_context)
                
                # === START MODIFICARE: ADAUGARE CONTEXT RESUME PENTRU AIO/DEBRID ===
                t_id = info_dict.get('tmdb_id') or params.get('tmdb_id')
                i_id = info_dict.get('imdb_id') or info_dict.get('imdb') or info_dict.get('IMDBNumber') or params.get('imdb_id')
                s_val = info_dict.get('Season') or info_dict.get('season') or params.get('season')
                e_val = info_dict.get('Episode') or info_dict.get('episode') or params.get('episode')
                
                final_resume_id = info_dict.get('mrsp_resume_id')
                if not final_resume_id:
                    base_val = ""
                    if i_id: base_val = "imdb_%s" % i_id
                    elif t_id: base_val = "tmdb_%s" % t_id
                    
                    if base_val:
                        if s_val and e_val:
                            final_resume_id = "%s_S%02dE%02d" % (base_val, int(s_val), int(e_val))
                        else:
                            final_resume_id = "%s_movie" % base_val

                service_params = {
                    'site': site, 'torrent': 'false', 'landing': link, 'link': link, 
                    'switch': switch, 'nume': nume, 'info': info_dict, 
                    'favorite': 'check', 'watched': 'check', 'mrsp_resume_id': final_resume_id
                }
                if kodi_context: service_params.update(kodi_context)
                if t_id: service_params['tmdb_id'] = str(t_id)
                if i_id: service_params['imdb_id'] = str(i_id)
                
                xbmcgui.Window(10000).setProperty('mrsp.data', str(service_params))
                xbmcgui.Window(10000).setProperty('mrsp.check_resume', 'true')
                log('[MRSP-OPENSITE] Context setat pentru Redare Directa (AIO/Debrid). Resume ID: %s' % final_resume_id)
                # === SFARSIT MODIFICARE ===

                # FIX SUBTITRARE
                _hw = xbmcgui.Window(10000)
                if t_id and str(t_id) not in ('None', ''):
                    for _p in ['TMDb_ID', 'tmdb_id', 'tmdb', 'VideoPlayer.TMDb', 'mrsp.tmdb_id']:
                        _hw.setProperty(_p, str(t_id))
                if i_id and str(i_id) not in ('None', ''):
                    for _p in ['IMDb_ID', 'imdb_id', 'imdb', 'VideoPlayer.IMDb',
                               'VideoPlayer.IMDBNumber', 'mrsp.imdb_id']:
                        _hw.setProperty(_p, str(i_id))
                if s_val:
                    try: _hw.setProperty('mrsp_season', str(int(s_val)))
                    except: pass
                if e_val:
                    try: _hw.setProperty('mrsp_episode', str(int(e_val)))
                    except: pass

                if info_dict.get('debrid_service') or info_dict.get('is_cached') or info_dict.get('aio_bypass_filter'):
                    try:
                        import re as _re2
                        from urllib.parse import urlparse as _up, urlunparse as _uup, quote as _uq
                        _pl = link
                        # Step 1: URL-encode invalid chars ([], spaces, etc.) in path and query for Kodi libcurl
                        _parsed = _up(_pl)
                        if _parsed.path or _parsed.query:
                            _safe = '/:@!$&\'()*+,;=-._~%'
                            _clean_path = _uq(_parsed.path, safe=_safe) if _parsed.path else _parsed.path
                            _clean_query = _uq(_parsed.query, safe=_safe) if _parsed.query else _parsed.query
                            if _clean_path != _parsed.path or _clean_query != _parsed.query:
                                _pl = _uup((_parsed.scheme, _parsed.netloc, _clean_path, _parsed.params, _clean_query, _parsed.fragment))
                        # Step 2: StremThru: encode ::stremthru:// → ::stremthru:%2F%2F
                        if 'stremthru' in _pl.lower() or info_dict.get('addon') == 'StremThru Store':
                            _m2 = _re2.search(r'::stremthru://(.+?==)', _pl, _re2.IGNORECASE)
                            if _m2:
                                _inner2 = _m2.group(1)
                                _enc2 = _inner2.replace('/', '%2F')
                                _pl = _pl[:_m2.start()] + '::stremthru:%2F%2F' + _enc2 + _pl[_m2.end():]
                                log('[STREMTHRU] Path encoded -> %s' % _pl[:180])
                            if '|' not in _pl:
                                _pl += '|User-Agent=' + _uq(randomagent(), safe='') + '&Connection=keep-alive'
                        play_link = _pl
                    except Exception as _e:
                        log('[PLAYER] URL encoding error: %s' % _e)
                        play_link = link
                else:
                    import resolveurl as urlresolver
                    play_link = urlresolver.resolve(link)
                    if not play_link: 
                        try:
                            from resources.lib import requests
                            headers = {'User-Agent': randomagent()}
                            red = requests.head(link, headers=headers, allow_redirects=False)
                            try: link = red.headers['Location'] + '|Cookie='+ quote(red.headers['Set-Cookie'])
                            except: link = red.headers['Location']
                        except:pass
                        play_link = link

                # ==============================================================
                # FIX EASYNEWS: NO SEEK (Prevenire erori conexiune)
                # ==============================================================
                try:
                    if __settings__.getSetting('easynews_noseek') != 'false':
                        is_en = False
                        if 'easynews' in str(info_dict.get('addon', '')).lower() or 'easynews' in str(info_dict.get('debrid_service', '')).lower():
                            is_en = True
                        if not is_en and ('easynews' in str(info_dict.get('name', '')).lower() or 'easynews' in play_link.lower() or 'easynews' in link.lower()):
                            is_en = True
                            
                        if is_en:
                            if '|' in play_link:
                                play_link += '&seekable=0'
                            else:
                                play_link += '|seekable=0'
                            log("[PLAYER] EasyNews detectat -> Adăugat seekable=0 la URL pentru a preveni erorile.")
                except Exception as e:
                    log("[PLAYER] Eroare aplicare EasyNews no-seek: %s" % str(e))
                # ==============================================================

                # --- LOGARE STREAM DATA AIO ---
                try:
                    stream_log_data = {
                        "name": nume or info_dict.get('Title', ''),
                        "url": play_link,
                        "quality": info_dict.get('Genre', 'SD'),
                        "title": info_dict.get('Title', nume or ''),
                        "size": format_bytes(info_dict.get('Size', info_dict.get('size', 'N/A'))),
                        "source_provider": info_dict.get('Genre', 'N/A'),
                        "server": info_dict.get('indexer', 'None'),
                        "provider_id": site or 'aiostreams',
                        "info": {
                            "debrid_service": info_dict.get('service', info_dict.get('debrid_service', 'None')),
                            "is_cached": info_dict.get('is_cached', False),
                            "is_cloud": info_dict.get('is_cloud', False),
                            "addon": info_dict.get('addon', 'None'),
                            "indexer": info_dict.get('indexer', 'None'),
                            "seeders": info_dict.get('seeders', 0),
                            "releaseGroup": info_dict.get('releaseGroup', '')
                        }
                    }
                    stream_dump = json.dumps(stream_log_data, indent=2, ensure_ascii=False)
                    log(f"[MRSP Lite] 🧲 STREAM DATA 🧲:\n{stream_dump}")
                except Exception as e:
                    log("Eroare logare STREAM DATA: %s" % str(e))
                # ------------------------------

                dp.update(100, message='Starting...')
                xbmc.sleep(100)
                dp.close()
                # FIX: Daca venim din fereastra POV sau script, setResolvedUrl nu merge.
                # Trebuie sa folosim xbmc.Player().play()
                # FIX: Dacă venim din fereastra POV (search) sau e rulare independentă, folosim redarea directă.
                # Dacă încercăm setResolvedUrl (player.run) pe o cale închisă, va eșua silențios!
                try:
                    if xbmcgui.getCurrentWindowDialogId() == 13000 or not sys.argv[1] or int(sys.argv[1]) <= 0 or get('from_search'):
                        xbmc.Player().play(play_link, liz)
                    else:
                        player().run(play_link, liz, params, link)
                except:
                    xbmc.Player().play(play_link, liz)
            except Exception as e:
                dp.update(0)
                dp.close()
                showMessage("Eroare", "%s" % e)
        else:
            if switch == 'torrent_links':
                torraction = torraction if torraction else ''
                try:
                    menu = getattr(torrents, site)().parse_menu(link, switch, info_dict, torraction=torraction)
                except TypeError as e:
                    log('[MRSP-OPENSITE] Eroare la descărcarea torrentului (probabil expirat): %s' % str(e))
                    # Încercăm să deschidem direct cu openTorrent ca fallback
                    try:
                        from resources.functions import openTorrent as openTorrentFunc
                        pars = {
                            'Turl': quote(link),
                            'info': quote(str(info_dict)),
                            'Tsite': site
                        }
                        openTorrentFunc(pars)
                    except Exception as e2:
                        log('[MRSP-OPENSITE] Fallback eșuat: %s' % str(e2))
                        showMessage('MRSP Lite', 'Link-ul torrentului a expirat. Caută din nou.', forced=True)
                    return
            else:
                # MODIFICARE: Eliminat logica streams.streamsites
                # Verificam doar daca e in torrentsites
                if site in torrents.torrentsites:
                    menu = getattr(torrents, site)().parse_menu(link, switch, info_dict, limit=limit)
                else: menu = ''
            
            if menu:
################################ MODIFICARE START: SUPORT POV PENTRU SUB-MENIURI (YTS) ################################
                # Daca suntem in sub-meniul YTS (get_torrent_links), afisam tot in fereastra POV
                # === FIX SUB-MENIURI COLORATE (YTS) ===
                if switch == 'get_torrent_links':
                    pov_sub_results = []
                    site_name = torrents.torrnames.get(site, {}).get('nume', 'YTS')
                    
                    for datas in menu:
                        pov_sub_results.append((
                            datas.get('nume'), 
                            datas.get('legatura'), 
                            datas.get('imagine') or info_dict.get('Poster'), # Folosim posterul filmului
                            datas.get('switch'), 
                            datas.get('info'), 
                            site, 
                            site_name
                        ))
                    
                    if pov_sub_results:
                        from resources.lib.windows.results_window import ResultsWindow
                        # Trimitem info_dict (meta) catre noua fereastra ca sa nu mai fie gri
                        sub_win = ResultsWindow('results.xml', ROOT, 'Default', '1080i', results=pov_sub_results, meta=info_dict)
                        sub_win.doModal()
                        selected_sub = sub_win.get_selected()
                        del sub_win
                        
                        if selected_sub:
                            sel = json.loads(selected_sub)
                            self.OpenSite({'site': sel['site'], 'link': sel['link'], 'switch': sel['switch'], 'nume': sel['nume'], 'info': sel['info'], 'favorite': 'check', 'watched': 'check'})
                        return
################################# MODIFICARE END #######################################################################
                for datas in menu:
                    isfolder = True
                    nume = datas.get('nume')
                    url = datas.get('legatura')
                    imagine = datas.get('imagine')
                    switch = datas.get('switch')
                    infoa = datas.get('info')
                    
                    params = {'site': site, 'link': url, 'switch': switch, 'nume': nume, 'info': infoa, 'favorite': 'check', 'watched': 'check'}
                    if kodi_context:
                        params.update(kodi_context)

                    # === FIX SALVARE ID-URI IN FAVORITE ===
                    # Ne asiguram ca ID-urile primite de la TMDB/Trakt sunt cimentate în dicționar
                    if get('tmdb_id'): params['tmdb_id'] = get('tmdb_id')
                    if get('imdb_id'): params['imdb_id'] = get('imdb_id')
                    if get('season'): params['season'] = get('season')
                    if get('episode'): params['episode'] = get('episode')
                    
                    if infoa and isinstance(infoa, dict):
                        if get('tmdb_id') and not infoa.get('tmdb_id'): infoa['tmdb_id'] = get('tmdb_id')
                        if get('imdb_id') and not infoa.get('imdb_id'): infoa['imdb_id'] = get('imdb_id')
                    # =======================================

                    if switch == 'get_links':
                        isfolder = False
                    
                    cm = []
                    addcm = datas.get('cm')
                    if addcm:
                        cm.extend(addcm)
                    
                    if not nume == 'Next':
                        if infoa and isinstance(infoa, dict):
                            # INCEPUT MODIFICARE: Curatare agresiva branding si mizerie
                            clean_query = infoa.get('Title') or nume
                            clean_query = re.sub(r'\[/?(?:B|I|COLOR.*?|UPPERCASE)\]', '', clean_query)
                            # Stergem site-urile si tag-urile (cu puncte sau spatii)
                            garbage = r'(?i)(?:www\s?\.\s?UIndex\s?\.\s?org|www\s?UIndex\s?org|Meteor|FileList|filelist\s?\.\s?io|filelist\s?io)'
                            tags = r'|(?:\b(?:FREE|DoubleUP|Double\s?Upload|INT|Internal|PROMOVAT|RO|ROSubbed|Dublat|Recomandat|Verificat|Aur|VIP|Recommended|Subitrare\s?Romana)\b)'
                            clean_query = re.sub(garbage + tags, '', clean_query)
                            clean_query = re.sub(r'^[ \t\-\.\:]+', '', clean_query).strip() # Sterge gunoiul de la inceput
                            
                            try:
                                from resources.lib import PTN
                                parsed = PTN.parse(re.sub(r'\.', ' ', clean_query))
                                if parsed.get('title'):
                                    new_title = str(parsed.get('title')).strip()
                                    if parsed.get('year'):
                                        new_title += ' %s' % str(parsed.get('year'))
                                    if parsed.get('season') is not None:
                                        new_title += ' S%02d' % int(parsed.get('season'))
                                        if parsed.get('episode') is not None:
                                            new_title += 'E%02d' % int(parsed.get('episode'))
                                    clean_query = new_title
                            except: pass
                            
                            imdb_param = ""
                            if infoa.get('imdb_id'): imdb_param = "&imdb_id=%s" % quote(str(infoa['imdb_id']))
                            elif infoa.get('imdb'): imdb_param = "&imdb_id=%s" % quote(str(infoa['imdb']))
                            
                            if infoa.get('imdb'): self.getMetacm(url, clean_query, cm, infoa.get('imdb'))
                            else: self.getMetacm(url, clean_query, cm)
                            
                            cm.append(('Caută Variante', 'Container.Update(%s?action=searchSites&modalitate=edit&query=%s&Stype=%s%s)' % (sys.argv[0], quote(clean_query), self.sstype, imdb_param)))
                            # SFARSIT MODIFICARE
                        
                        if self.favorite(params):
                            nume = '[COLOR yellow]Fav[/COLOR] - %s' % nume
                            cm.append(self.CM('favorite', 'delete', url, nume))
                        else: cm.append(self.CM('favorite', 'save', url, nume, str(params)))
                        
                        if self.watched(params):
                            if isinstance(params.get('info'), dict):
                                params['info'].update({'playcount': 1, 'overlay': 7})
                            cm.append(self.CM('watched', 'delete', url))
                        else:
                            cm.append(self.CM('watched', 'save', datas.get('landing', url), params=str(params)))
                        
                        if self.youtube == '1':
                            cm.append(('Caută în Youtube', 'RunPlugin(%s?action=YoutubeSearch&url=%s)' % (sys.argv[0], quote(nume))))
                        
                        if datas.get('landing'): params.update({'landing': datas.get('landing')})
                        if datas.get('subtitrare'): params.update({'subtitrare': datas.get('subtitrare')})

                    if handle:
                        if handle == '1':
                            # MODIFICARE: Verificam doar torenti
                            if site in torrents.torrentsites:
                                name = torrents.torrnames.get(site, {}).get('nume')
                            else:
                                name = 'Unknown'
                            
                            if not new:
                                all_links.append(['[COLOR red]%s:[/COLOR] %s' % (name, nume), 'OpenSite', params, imagine, cm])
                            else:
                                all_links_new.append(['[COLOR red]%s:[/COLOR] %s' % (name, nume), 'OpenSite', params, imagine, cm])
                        elif handle == '2':
                            if not new:
                                all_links.append([nume, 'OpenSite', params, imagine, cm])
                            else:
                                all_links_new.append([nume, 'OpenSite', params, imagine, cm])
                    else:
                        listings.append(self.drawItem(title=nume, action='OpenSite', link=params, image=imagine, contextMenu=cm, isFolder=isfolder))

                if not handle:
                    xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
                    xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
            else:
                if not handle:
                    xbmcplugin.addDirectoryItems(int(sys.argv[1]), [], 0)
                    xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
        
        if new:
            return all_links_new
    

    def recents(self, params):
        import traceback
        import ast

        # =========================================================================
        # --- FUNCTII INTERNE PENTRU SORTARE ---
        # =========================================================================
        def size_to_num(s):
            if not s: return 0
            if type(s).__name__ in ('int', 'float', 'long'): return float(s)
            try:
                s = str(s).upper().replace(',', '.')
                match = re.search(r'(\d+(?:\.\d+)?)\s*([KMGT]?B)', s)
                if not match: return 0
                val, unit = float(match.group(1)), match.group(2)
                mult = {'TB': 1024**4, 'GB': 1024**3, 'MB': 1024**2, 'KB': 1024, 'B': 1}.get(unit, 1)
                return val * mult
            except: return 0

        def extract_size(item):
            try:
                params_dict = item[2] if isinstance(item[2], dict) else {}
                info = params_dict.get('info', {})
                
                if type(info).__name__ in ('str', 'unicode', 'basestring'):
                    try: info = ast.literal_eval(info)
                    except: info = {}
                if not isinstance(info, dict):
                    info = {}
                    
                sz_str = info.get('Size') or info.get('size')
                
                if not sz_str or str(sz_str).strip() == '':
                    nume_curat = re.sub(r'\[.*?\]', '', str(item[0]))
                    m = re.search(r'(\d+(?:[.,]\d+)?)\s*([KMGT]B)', nume_curat, re.IGNORECASE)
                    if m: sz_str = m.group(0)
                    
                return size_to_num(sz_str)
            except: return 0

        def extract_name(item):
            try:
                nume = str(item[0])
                nume = re.sub(r'\[.*?\]', '', nume)
                nume = re.sub(r'\(\d+(?:[.,]\d+)?\s*[KMGT]?B\)', '', nume, flags=re.IGNORECASE)
                nume = re.sub(r'^[ \t\-\.\:]+', '', nume)
                return nume.strip().lower()
            except: return ""

        def extract_resolution(item):
            try:
                nume = str(item[0]).upper()
                if any(x in nume for x in ['2160P', '4K', 'UHD']): return 4
                elif '1080P' in nume or '1080I' in nume or 'FHD' in nume: return 3
                elif '720P' in nume or 'HDTV' in nume: return 2
                return 1 # SD
            except: return 1

        def extract_site_priority(item):
            try:
                params_dict = item[2] if isinstance(item[2], dict) else {}
                site = params_dict.get('site', '')
                prio = {'filelist': 1, 'seedfile': 2, 'speedapp': 2, 'yts': 3, 'aiostreams': 4, 'uindex': 5, 'torrentio': 6, 'corncastle': 7,'mediafusion': 8, 'meteor': 9, 'comet': 10, 'heartive': 11}
                return prio.get(site, 99)
            except: return 99

        def extract_seeds(item):
            try:
                nume_curat = re.sub(r'\[/?COLOR.*?\]', '', str(item[0]))
                m = re.search(r'\[S(?:/L)?:\s*(\d+)', nume_curat)
                return int(m.group(1)) if m else 0
            except: return 0

        # =========================================================================
        # --- LOGICA PRINCIPALA ---
        # =========================================================================
        rtype = __alltr__
        all_links = []
        page = int(params.get('page', 1))
        sort_by = params.get('Sortby', 'seed')
        
        sites_with_recents = ['filelist', 'speedapp', 'seedfile', 'yts', 'uindex']
        active_recents_sites = [s for s in rtype if s in sites_with_recents]

        params['page'] = page
        result = thread_me(active_recents_sites, params, 'recente')
        
        try: resultitems = result.iteritems()
        except: resultitems = result.items()
        
        for key, value in resultitems:
            if value: all_links.extend(value)
        
        # =========================================================================
        # --- SORTARE BLINDATA ---
        # =========================================================================
        try:
            if sort_by == 'seed':
                all_links.sort(key=extract_seeds, reverse=True)
            elif sort_by == 'size':
                all_links.sort(key=extract_size, reverse=True)
            elif sort_by == 'name':
                all_links.sort(key=extract_name)
            elif sort_by == 'site':
                 all_links.sort(key=lambda x: (extract_site_priority(x), -extract_resolution(x), -extract_size(x)))
        except: pass

        # --- PREGATIRE REZULTATE PENTRU POV ---
        pov_results = []
        for nume, action, link_params, imagine, cm in all_links:
            try:
                check_nume = re.sub(r'\[/?(?:B|I|COLOR.*?)\]', '', ensure_str(nume)).strip().lower()
                if any(x in check_nume for x in ['next', 'pagina', 'următoarea', 'urmatoarea', '>>']):
                    continue
                    
                site_id = link_params.get('site')
                site_name = torrents.torrnames.get(site_id, {}).get('nume', 'Indisponibil')
                
                current_switch = link_params.get('switch')
                if site_id == 'yts' and current_switch != 'torrent_links': current_switch = 'get_torrent_links'

                pov_results.append((nume, link_params.get('link'), imagine, current_switch, link_params.get('info'), site_id, site_name))
            except: continue

        titles = {'seed': 'Recente (Seederi)', 'size': 'Recente (Mărime)', 'name': 'Recente (Nume)', 'site': 'Recente (Site-uri)'}
        win_title = titles.get(sort_by, 'Torrente Recente') + ' - Pagina %d' % page
        found_meta = {'Title': win_title, 'Plot': 'Afișare cele mai noi încărcări de pe trackerele active.', 'Poster': recents_icon}

################################ MODIFICARE START: CURATARE ARTIFICIU ################################
        # Stergem elementul "Se incarca" pentru ca l-am pus sa ruleze ca script (isFolder=False)
        # Apelam doar un succeeded=False pentru a inchide curat firul de loading
        xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=False, cacheToDisc=False)
################################# MODIFICARE END #####################################################
        
        try:
            from resources.lib.windows.results_window import ResultsWindow
            while True:
                win = ResultsWindow('results.xml', ROOT, 'Default', '1080i', results=pov_results, meta=found_meta)
                win.doModal()
                selected_json = win.get_selected()
                del win

                if not selected_json: break
                    
                sel = json.loads(selected_json)
                
                if sel.get('site') == 'system':
                    try: 
                        new_p = ast.literal_eval(sel.get('link'))
                    except: 
                        new_p = params.copy()
                        new_p['page'] = page + 1
                    
                    self.recents(new_p)
                    return

                if sel.get('special_action') == 'search_variants':
                    q = sel.get('search_query')
                    xbmc.executebuiltin('Container.Update(%s?action=searchSites&modalitate=edit&query=%s&Stype=%s)' % (sys.argv[0], quote(q), self.sstype))
                    return

                self.OpenSite({'site': sel['site'], 'link': sel['link'], 'switch': sel['switch'], 'nume': sel['nume'], 'info': sel['info'], 'favorite': 'check', 'watched': 'check'})

                if sel.get('switch') == 'torrent_links':
                    break
        except Exception as e:
            log('[MRSP-POV] EROARE FATALA LA AFISARE FEREASTRA POV: %s' % str(e))
            
################################# MODIFICARE END #######################################################################

    def favorite(self, params):
        listings = []
        get = params.get
        action = get('favorite')
        page = get('page') or '1'
        if action == "save":
            save_fav(unquote(get('nume')), unquote(get('favoritelink')), unquote(get('detalii')), get('norefresh'))
        elif action == "check":
            check_link = '%s' % (get('link') or get('landing'))
            check = get_fav(unquote(check_link))
            if check: return True
            else: return False
        elif action == "delete":
            del_fav(unquote(get('favoritelink')), get('norefresh'))

        elif action == "print":
            favs = get_fav(page=int(page))
            pov_results = []
            
            if favs:
                for fav in favs:
                    if fav[1]:
                        try:
                            fav_info = eval(fav[3])
                            names = fav_info.get('site')
                            
                            if str(names).startswith('tmdb_fav_'):
                                continue

                            site_name = 'Indisponibil'
                            if names in torrents.torrentsites:
                                site_name = torrents.torrnames.get(names).get('nume')
                            
                            nume = fav[2]
                            link = fav_info.get('link')
                            switch = fav_info.get('switch', 'torrent_links')
                            info_dict = fav_info.get('info', {})
                            
                            # === FIX CITIRE ID-URI DIN FAVORITE ===
                            if fav_info.get('tmdb_id') and not info_dict.get('tmdb_id'): info_dict['tmdb_id'] = fav_info['tmdb_id']
                            if fav_info.get('imdb_id') and not info_dict.get('imdb_id'): info_dict['imdb_id'] = fav_info['imdb_id']
                            if fav_info.get('season') and not info_dict.get('Season'): info_dict['Season'] = fav_info['season']
                            if fav_info.get('episode') and not info_dict.get('Episode'): info_dict['Episode'] = fav_info['episode']
                            # =======================================
                            
                            # Curatare titlu pentru afisare
                            nume_display = '[COLOR red]%s:[/COLOR] %s' % (site_name, nume)
                            
                            pov_results.append((nume_display, link, '', switch, info_dict, names, site_name))
                        except: continue

                # Paginare conditionata
                if len(pov_results) >= 100: # Afisam Next doar daca avem o pagina plina (50 iteme)
                    next_params = {'site': 'site', 'favorite': 'print', 'page': str(int(page) + 1)}
                    pov_results.append(('PAGINA URMATOARE %d >>' % (int(page) + 1), str(next_params), '', '', {}, 'system', ''))
            
            # Deschidere Fereastra POV
            found_meta = {'Title': 'Favorite - Pag %s' % page, 'Plot': 'Lista ta de torrente favorite.', 'Poster': fav_icon}
            
            from resources.lib.windows.results_window import ResultsWindow
            # Inchidem loading-ul Kodi
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=False, cacheToDisc=False)
            
            while True:
                win = ResultsWindow('results.xml', ROOT, 'Default', '1080i', results=pov_results, meta=found_meta)
                win.doModal()
                selected_json = win.get_selected()
                del win

                if not selected_json: break
                
                sel = json.loads(selected_json)
                
                # Next Page
                if sel.get('site') == 'system':
                    try: new_p = eval(sel.get('link'))
                    except: new_p = {'site': 'site', 'favorite': 'print', 'page': str(int(page) + 1)}
                    self.favorite(new_p)
                    return

                # Refresh după ștergere favorit
                if sel.get('special_action') == 'refresh_favorites':
                    self.favorite({'site': 'site', 'favorite': 'print', 'page': page})
                    return

                # Meniu Contextual (Search Variants)
                if sel.get('special_action') == 'search_variants':
                    q = sel.get('search_query')
                    xbmc.executebuiltin('Container.Update(%s?action=searchSites&modalitate=edit&query=%s&Stype=%s)' % (sys.argv[0], quote(q), self.sstype))
                    return

                # Play
                self.OpenSite({'site': sel['site'], 'link': sel['link'], 'switch': sel['switch'], 'nume': sel['nume'], 'info': sel['info'], 'favorite': 'check', 'watched': 'check'})
                
                # Inchide fereastra daca am dat Play (ca sa vedem filmul)
                if sel.get('switch') in ['torrent_links', 'play']:
                    break


    def watched(self, params):
        listings = []
        get = params.get
        action = get('watched')
        page = get('page') or '1'
        elapsed = get('elapsed')
        total = get('total')
        
        if action == 'save':
            kodi_dbtype = get('kodi_dbtype')
            kodi_dbid = get('kodi_dbid')
            kodi_path = get('kodi_path')
            
            save_watched(
                unquote(get('watchedlink')), 
                unquote(get('detalii')), 
                '1' if get('norefresh') else None, 
                elapsed, 
                total,
                kodi_dbtype=kodi_dbtype,
                kodi_dbid=kodi_dbid,
                kodi_path=kodi_path
            )
        elif action == 'delete':
            delete_watched(unquote(get('watchedlink')))
        elif action == 'check':
            return get_watched(unquote(get('link')))
        elif action == 'list':
            try:
                watch = list_watched(int(page))
            except:
                watch = []
            
            # Resume-urile parțiale se afișează DOAR pe prima pagină
            # și DOAR dacă nu există deja o intrare completă pentru același titlu
            if int(page) == 1:
                try:
                    resume = list_partial_watched(1)
                    if resume:
                        # Creăm un set cu titlurile deja vizionate complet
                        watched_titles = set()
                        for w in watch:
                            try: watched_titles.add(w[1])  # title column
                            except: pass
                        
                        # Adăugăm doar resume-urile care NU au echivalent complet
                        for r in resume:
                            try:
                                if r[1] not in watched_titles:
                                    watch.append(r)
                            except:
                                watch.append(r)
                except:
                    pass
            
            pov_results = []
            
            if watch:
                if resume: 
                    try: watch = sorted(watch, key=lambda x: x[4], reverse=True)
                    except: pass
                
                for watcha in watch:
                    try:
                        if not watcha or len(watcha) < 3: continue
                        
                        try:
                            if watcha[4]:
                                watchtime = time.strftime('%d-%m-%Y %H:%M:%S', time.localtime(int(watcha[4])))
                            else: watchtime = ''
                        except: watchtime = ''
                        
                        try: watcha_info = eval(watcha[2])
                        except: 
                            try: watcha_info = eval(unquote(watcha[2]))
                            except: continue
                        
                        if not isinstance(watcha_info, dict): continue
                        if not watcha_info.get('info'): watcha_info['info'] = {}

                        # === FIX CITIRE ID-URI DIN ISTORIC ===
                        if watcha_info.get('tmdb_id') and not watcha_info['info'].get('tmdb_id'): watcha_info['info']['tmdb_id'] = watcha_info['tmdb_id']
                        if watcha_info.get('imdb_id') and not watcha_info['info'].get('imdb_id'): watcha_info['info']['imdb_id'] = watcha_info['imdb_id']
                        if watcha_info.get('season') and not watcha_info['info'].get('Season'): watcha_info['info']['Season'] = watcha_info['season']
                        if watcha_info.get('episode') and not watcha_info['info'].get('Episode'): watcha_info['info']['Episode'] = watcha_info['episode']
                        # =======================================

                        wtitle = watcha_info.get('info', {}).get('Title', '')
                        wnume = watcha_info.get('nume') or wtitle or 'Necunoscut'
                        
                        names = watcha_info.get('site')
                        if names == 'kodi_library': name = 'Biblioteca Kodi'
                        elif names in torrents.torrentsites: name = torrents.torrnames.get(names).get('nume')
                        else: name = 'Necunoscut'
                        
                        partialdesc = ''
                        if len(watcha) == 6:
                            partialdesc = '[COLOR yellow]%s din %s[/COLOR] ' % (datetime.timedelta(seconds=int(float(watcha[3]))), datetime.timedelta(seconds=int(float(watcha[5]))))
                            try: watcha_info['info']['seek_time'] = watcha[3]
                            except: pass

                        nume_display = '%s%s[COLOR red]%s:[/COLOR] %s' % (partialdesc, (('%s ' % watchtime) if watchtime else ''), name, wnume)
                        
                        pov_results.append((
                            nume_display, 
                            watcha_info.get('link'), 
                            '', 
                            watcha_info.get('switch'), 
                            watcha_info.get('info'), 
                            names, 
                            name
                        ))
                    except: continue
                
                # Paginare conditionata
                if len(pov_results) >= 100: # Afisam Next doar daca avem o pagina plina (50 iteme)
                    next_params = {'watched': 'list', 'page': str(int(page) + 1)}
                    pov_results.append(('PAGINA URMATOARE %d >>' % (int(page) + 1), str(next_params), '', '', {}, 'system', ''))
            
            # Deschidere Fereastra POV
            found_meta = {'Title': 'Văzute - Pag %s' % page, 'Plot': 'Lista filmelor vizionate sau începute.', 'Poster': seen_icon}
            
            from resources.lib.windows.results_window import ResultsWindow
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=False, cacheToDisc=False)
            
            while True:
                win = ResultsWindow('results.xml', ROOT, 'Default', '1080i', results=pov_results, meta=found_meta)
                win.doModal()
                selected_json = win.get_selected()
                del win

                if not selected_json: break
                
                sel = json.loads(selected_json)
                
                if sel.get('site') == 'system':
                    try: new_p = eval(sel.get('link'))
                    except: new_p = {'watched': 'list', 'page': str(int(page) + 1)}
                    self.watched(new_p)
                    return

                if sel.get('special_action') == 'search_variants':
                    q = sel.get('search_query')
                    xbmc.executebuiltin('Container.Update(%s?action=searchSites&modalitate=edit&query=%s&Stype=%s)' % (sys.argv[0], quote(q), self.sstype))
                    return

                # Play
                if sel.get('site') == 'kodi_library':
                    xbmc.executebuiltin('PlayMedia(%s)' % sel.get('link'))
                    break # Inchidem fereastra pentru redare locala
                else:
                    self.OpenSite(sel) # Aici se trimit toti parametrii salvati in istoric
                    if sel.get('switch') in ['torrent_links', 'play']:
                        break

            
    def openSettings(self, params={}):
        if params.get('script') == 'torrent2http':
            xbmcaddon.Addon(id='script.module.torrent2http').openSettings()
        else:
            __settings__.openSettings()
    
    def openTorrent(self, params={}):
        listings = []
        get = params.get
        
        # Setam flag-urile
        xbmcgui.Window(10000).setProperty('mrsp_returning_from_playback', 'true')
        xbmcgui.Window(10000).setProperty('mrsp_active_playback', 'true')

        info = unquote(get("info"),'')
        try:
            info = eval(info) if info else {}
        except: pass
        
# --- Preluare ID-uri (FARA BLEEDING) ---
        tmdb_id = info.get('tmdb_id')
        imdb_id = info.get('imdb_id') or info.get('imdb') or info.get('IMDBNumber')
        
        # Curatam id-urile de resturi
        if str(tmdb_id).lower() == 'none' or not str(tmdb_id).strip(): tmdb_id = None
        if str(imdb_id).lower() == 'none' or not str(imdb_id).strip(): imdb_id = None
        # -----------------------

        site = unquote(get("site"),'')
        infog = info
        info = str(info)
        url = unquote(get("url"),None)
        if not url: url = unquote(get("link"),None)
        files = unquote(get("files"),'')
        clickactiontype = __settings__.getSetting('clickactiontype')
        if not files:
            from resources.lib.mrspplayer import MRPlayer
            filename, files = MRPlayer().start(url,browse=True)
        if files:
            if py3:
                if isinstance(files, str):
                    files = eval(files)
            else:
                if isinstance(files, basestring):
                    files = eval(files)
            
            transPath = xbmcvfs.translatePath if py3 else xbmc.translatePath
            try: addonpath = transPath(ROOT.decode('utf-8'))
            except: addonpath = transPath(ROOT)
            
            from resources.lib.windows.browse_torrents import BrowseTorrentsXML
            window = BrowseTorrentsXML('browse_torrents.xml', addonpath, 'Default', files=files, info=info, link=url, site=site)
            action, identifier = window.run()
            del window
            if action == 'Play':
                # Reconstruim pars cu ID-urile in info
                if isinstance(info, str):
                    try: info_dict = eval(info)
                    except: info_dict = {}
                else: info_dict = info
                
                if tmdb_id: info_dict['tmdb_id'] = tmdb_id
                if imdb_id: info_dict['imdb_id'] = imdb_id
                
                pars = {'Turl': quote(url),
                        'Tid': identifier,
                        'info': quote(str(info_dict)),
                        'download': 'true' if clickactiontype == '3' else 'false',
                        'Tsite': site}
                
                # Apelam functia globala openTorrent din functions.py
                from resources.functions import openTorrent as openTorrentFunc
                openTorrentFunc(pars)
    
    def openTorrenterSettings(self, params={}):
        xbmcaddon.Addon(id='plugin.video.torrenter').openSettings()
        
    def openResolverSettings(self, params={}):
        xbmcaddon.Addon(id='script.module.resolveurl').openSettings()
    
    def searchSites(self, params={}):
        from resources.functions import get_show_ids_from_tmdb, get_movie_ids_from_tmdb
        
        # FIX: Setam content type 'videos' ca skin-ul sa stie sa afiseze lista (Control 55)
        # Daca e gol, Kodi nu randeaza containerul si da eroarea de focus.
        xbmcplugin.setContent(int(sys.argv[1]), 'videos')
        
        # Curățare parametri (Protecție împotriva TMDb Helper sau altor addon-uri care trimit '_')
        if str(params.get('tmdb_id')).lower() in ('none', 'null', '', '_'): params['tmdb_id'] = None
        if str(params.get('imdb_id')).lower() in ('none', 'null', '', '_'): params['imdb_id'] = None
        
        # === START MODIFICARE: CURATARE CONTEXT VECHI ===
        # Stergem datele despre episodul anterior pentru a nu se amesteca cu cel nou
        # daca utilizatorul navigheaza rapid intre episoade.
        xbmcgui.Window(10000).clearProperty('mrsp.playback.info')
        xbmcgui.Window(10000).clearProperty('mrsp.last_search_term') # Fortam si re-scanarea listei daca e nevoie
        # === SFARSIT MODIFICARE ===
        
        listings = []
        get = params.get

        # ===== START MODIFICARE: Preluam ID-urile =====
        try:
            playback_data = {}
            
            # Caz 1: TMDb Helper Episod (vine cu 'showname', 'season', 'episode')
            if get('showname') and get('mediatype') == 'episode':
                showname = unquote(get('showname'))
                playback_data = {
                    'showname': showname,
                    'mediatype': get('mediatype'),
                    'season': get('season'),
                    'episode': get('episode')
                }
                
                if get('tmdb_id'): playback_data['tmdb_id'] = get('tmdb_id')
                if get('imdb_id'): playback_data['imdb_id'] = get('imdb_id')
                
                # Dacă NU avem ID-uri, le obținem de la TMDb API
                if not playback_data.get('tmdb_id') or not playback_data.get('imdb_id'):
                    try:
                        api_tmdb, api_imdb = get_show_ids_from_tmdb(showname)
                        if api_tmdb and not playback_data.get('tmdb_id'):
                            playback_data['tmdb_id'] = api_tmdb
                            log('[MRSP-SEARCH] TMDb ID obținut de la API: %s' % api_tmdb)
                        if api_imdb and not playback_data.get('imdb_id'):
                            playback_data['imdb_id'] = api_imdb
                            log('[MRSP-SEARCH] IMDb ID obținut de la API: %s' % api_imdb)
                    except Exception as e:
                        log('[MRSP-SEARCH] Eroare la obținerea ID-urilor: %s' % str(e))

            # Caz 2: TMDb Helper Film (vine cu 'mediatype=movie' și 'cuvant')
            elif get('mediatype') == 'movie':
                cuvant = unquote(get('cuvant', ''))
                
                match_year = re.search(r'\b(19|20\d{2})\s*$', cuvant.strip())
                if match_year:
                    title = cuvant[:match_year.start()].strip()
                    year = match_year.group(1)
                else:
                    title = cuvant.strip()
                    year = None
                
                playback_data = {
                    'mediatype': 'movie',
                    'title': title
                }
                
                if get('tmdb_id'): playback_data['tmdb_id'] = get('tmdb_id')
                if get('imdb_id'): playback_data['imdb_id'] = get('imdb_id')
                
                if not playback_data.get('tmdb_id') or not playback_data.get('imdb_id'):
                    try:
                        api_tmdb, api_imdb = get_movie_ids_from_tmdb(title, year)
                        if api_tmdb and not playback_data.get('tmdb_id'):
                            playback_data['tmdb_id'] = api_tmdb
                            log('[MRSP-SEARCH] Film TMDb ID: %s' % api_tmdb)
                        if api_imdb and not playback_data.get('imdb_id'):
                            playback_data['imdb_id'] = api_imdb
                            log('[MRSP-SEARCH] Film IMDb ID: %s' % api_imdb)
                    except Exception as e:
                        log('[MRSP-SEARCH] Eroare film: %s' % str(e))

            # =====================================================================
            # Caz 3: Meniu Contextual cu EPISOD din biblioteca Kodi
            # IMPORTANT: Trebuie să obținem ID-urile SERIALULUI, nu ale episodului!
            # =====================================================================
            elif get('kodi_dbtype') == 'episode' and get('kodi_dbid'):
                playback_data['kodi_dbtype'] = get('kodi_dbtype')
                playback_data['kodi_dbid'] = get('kodi_dbid')
                
                # ID-ul IMDb primit poate fi al episodului - trebuie să luăm al serialului!
                episode_imdb = get('imdb_id')  # Salvăm pentru referință
                
                if get('tmdb_id'): 
                    playback_data['tmdb_id'] = get('tmdb_id')
                
                # Dacă NU avem tmdb_id SAU imdb e al episodului (fără tt sau scurt)
                needs_show_ids = False
                if not get('tmdb_id'):
                    needs_show_ids = True
                elif episode_imdb and (not episode_imdb.startswith('tt') or len(episode_imdb) < 9):
                    # IMDb al serialului e de forma tt12345678 (min 9 caractere)
                    # Dacă e mai scurt, probabil e al episodului
                    needs_show_ids = True
                
                if needs_show_ids:
                    try:
                        import json
                        # Obținem titlul serialului din biblioteca Kodi
                        json_query = {
                            "jsonrpc": "2.0",
                            "method": "VideoLibrary.GetEpisodeDetails",
                            "params": {
                                "episodeid": int(get('kodi_dbid')),
                                # MODIFICARE: Cerem si season, episode, title explicit
                                "properties": ["showtitle", "tvshowid", "season", "episode", "title"]
                            },
                            "id": 1
                        }
                        result = xbmc.executeJSONRPC(json.dumps(json_query))
                        result_dict = json.loads(result)
                        ep_details = result_dict.get('result', {}).get('episodedetails', {})
                        showtitle = ep_details.get('showtitle', '')
                        tvshowid = ep_details.get('tvshowid')
                        playback_data['showname'] = showtitle # Trimitem explicit numele către serviciu
                        
                        # MODIFICARE: Salvam datele exacte despre episod in context
                        if ep_details.get('season') is not None:
                            playback_data['season'] = ep_details.get('season')
                        if ep_details.get('episode') is not None:
                            playback_data['episode'] = ep_details.get('episode')
                        playback_data['mediatype'] = 'episode'
                        if ep_details.get('title'):
                            playback_data['title'] = ep_details.get('title')
                        # SFARSIT MODIFICARE

                        log('[MRSP-SEARCH] Episod din Kodi: showtitle="%s", tvshowid=%s' % (showtitle, tvshowid))
                        
                        if showtitle:
                            # Căutăm ID-urile SERIALULUI pe TMDb
                            api_tmdb, api_imdb = get_show_ids_from_tmdb(showtitle)
                            if api_tmdb:
                                playback_data['tmdb_id'] = api_tmdb
                                log('[MRSP-SEARCH] TMDb ID serial: %s' % api_tmdb)
                            if api_imdb:
                                playback_data['imdb_id'] = api_imdb
                                log('[MRSP-SEARCH] IMDb ID serial: %s (înlocuit episod: %s)' % (api_imdb, episode_imdb))
                    except Exception as e:
                        log('[MRSP-SEARCH] Eroare la obținerea ID-urilor serial: %s' % str(e))
                else:
                    # Avem deja ID-uri valide
                    if episode_imdb:
                        playback_data['imdb_id'] = episode_imdb

            # Caz 4: Alte contexte (filme din Kodi, etc.)
            else:
                if get('kodi_dbtype'): 
                    playback_data['kodi_dbtype'] = get('kodi_dbtype')
                    playback_data['kodi_dbid'] = get('kodi_dbid')
                
                if get('imdb_id'): playback_data['imdb_id'] = get('imdb_id')
                if get('tmdb_id'): playback_data['tmdb_id'] = get('tmdb_id')
                if get('season'): playback_data['season'] = get('season')
                if get('episode'): playback_data['episode'] = get('episode')

                # === START FIX EXTRACTION FROM CUVANT ===
                cuvant_check = unquote(get('cuvant') or get('query') or '')
                if cuvant_check and not (playback_data.get('season') and playback_data.get('episode')):
                    m_se = re.search(r'(?i)\bS(\d+)(?:[._ -]*E(\d+))?\b', cuvant_check)
                    if m_se:
                        if not playback_data.get('season'): playback_data['season'] = m_se.group(1)
                        if not playback_data.get('episode') and m_se.group(2): playback_data['episode'] = m_se.group(2)
                        playback_data['mediatype'] = 'episode' if m_se.group(2) else 'tv'
                # === END FIX EXTRACTION ===
                
                # === MODIFICARE ANGELITTO: Extrage ID-uri si din parametrul 'info' (folosit de meniurile Trakt) ===
                if not playback_data.get('tmdb_id') or not playback_data.get('imdb_id'):
                    try:
                        info_param = get('info')
                        if info_param:
                            import ast
                            info_dict_param = ast.literal_eval(unquote(info_param))
                            if isinstance(info_dict_param, dict):
                                if not playback_data.get('tmdb_id') and info_dict_param.get('tmdb_id'):
                                    playback_data['tmdb_id'] = info_dict_param['tmdb_id']
                                if not playback_data.get('imdb_id') and info_dict_param.get('imdb_id'):
                                    playback_data['imdb_id'] = info_dict_param['imdb_id']
                    except: pass
                # =================================================================================================

                # =================================================================================================

            # === START MODIFICARE: FIX ID EPISOD -> ID SERIAL PENTRU TRACKERE ===
            # Verificăm dacă suntem pe un episod și dacă avem numele serialului.
            # Trackerele caută pack-uri după ID-ul IMDb al Serialului, nu al Episodului.
            if playback_data.get('mediatype') == 'episode' or get('mediatype') == 'episode':
                s_name = playback_data.get('showname') or get('showname')
                if s_name:
                    s_name = unquote(s_name)
                    log('[MRSP-SEARCH] Detectat context episod pt. "%s". Verific ID-urile de Serial...' % s_name)
                    api_tmdb, api_imdb = get_show_ids_from_tmdb(s_name)
                    if api_imdb:
                        log('[MRSP-SEARCH] Înlocuiesc ID IMDb Episod cu ID IMDb Serial: %s' % api_imdb)
                        playback_data['imdb_id'] = api_imdb
                    if api_tmdb:
                        playback_data['tmdb_id'] = api_tmdb
            # === SFÂRȘIT MODIFICARE ===


            # Salvam in fereastra 10000
            if playback_data:
                import json
                window = xbmcgui.Window(10000)
                
                # NORMALIZARE: Obținem MEREU imdb_id când avem doar tmdb_id
                if playback_data.get('tmdb_id') and not playback_data.get('imdb_id'):
                    try:
                        # 1. Verificăm playback_data (setat în cazurile 1-4 de mai sus)
                        is_tv = (playback_data.get('mediatype') in ['episode', 'tv', 'tvshow'] or 
                                 playback_data.get('season') is not None or
                                 playback_data.get('showname'))
                        
                        # 2. Dacă încă nu știm, verificăm parametrul 'info' (vine din TMDb/Trakt)
                        if not is_tv:
                            try:
                                info_param = get('info')
                                if info_param:
                                    import ast
                                    info_check = ast.literal_eval(unquote(str(info_param)))
                                    if isinstance(info_check, dict):
                                        if info_check.get('mediatype') in ['episode', 'tvshow', 'season']:
                                            is_tv = True
                                        elif info_check.get('Season') or info_check.get('season'):
                                            is_tv = True
                                        elif info_check.get('TVShowTitle'):
                                            is_tv = True
                            except: pass
                        
                        # 3. Dacă încă nu știm, verificăm termenul de căutare (S01E03)
                        if not is_tv:
                            cuvant_check = unquote(get('cuvant') or get('query') or '')
                            if re.search(r'(?i)\bS\d+', cuvant_check):
                                is_tv = True
                        
                        media_type_conv = 'tv' if is_tv else 'movie'
                        log('[MRSP-SEARCH] Normalizare: tmdb=%s, detectat ca "%s"' % (playback_data['tmdb_id'], media_type_conv))
                        
                        imdb_conv = convert_tmdb_to_imdb(playback_data['tmdb_id'], media_type_conv)
                        if imdb_conv:
                            playback_data['imdb_id'] = imdb_conv
                            log('[MRSP-SEARCH] IMDb normalizat din TMDb (%s): %s -> %s' % (media_type_conv, playback_data['tmdb_id'], imdb_conv))
                    except: pass
                
                window.setProperty('mrsp.playback.info', json.dumps(playback_data))
                log('[MRSP-SEARCH] Context salvat: %s' % json.dumps(playback_data))

        except Exception as e:
            log('[MRSP-SEARCH] Eroare salvare context: %s' % str(e))
        # ===== SFÂRȘIT MODIFICARE =====

        # ===== START MODIFICARE NOUA: Suprascriere logica pentru TMDb Helper =====
        if get('showname') and get('season') and get('episode'):
            search_mode = __settings__.getSetting('context_trakt_search_mode')
            showname = unquote(get('showname'))
            try:
                season = int(get('season'))
                episode = int(get('episode'))
                
                term_full = '%s S%02dE%02d' % (showname, season, episode)
                term_season = '%s S%02d' % (showname, season)
                
                if search_mode == '0': # Edit Box
                    params['searchSites'] = None 
                    params['modalitate'] = 'edit'
                    params['query'] = quote(term_full)
                    log('[MRSP-SEARCH] TMDb Helper Override: Mod Edit Box activat pentru %s' % term_full)
                    
                elif search_mode == '1': # D1 (Sezon + Episod)
                    params['cuvant'] = quote(term_full)
                    log('[MRSP-SEARCH] TMDb Helper Override: Mod D1 (S+E) activat: %s' % term_full)
                    
                elif search_mode == '2': # D2 (Doar Sezon)
                    params['cuvant'] = quote(term_season)
                    log('[MRSP-SEARCH] TMDb Helper Override: Mod D2 (S) activat: %s' % term_season)
                    
            except: pass
            
        elif get('mediatype') == 'movie' and get('cuvant'):
             search_mode = __settings__.getSetting('context_trakt_search_mode')
             if search_mode == '0':
                 params['searchSites'] = None
                 params['modalitate'] = 'edit'
                 params['query'] = get('cuvant')
                 log('[MRSP-SEARCH] TMDb Helper Override: Mod Edit Box activat pentru Film')
        # ===== SFARSIT MODIFICARE NOUA =====
      
        if get('Stype'): stype = get('Stype')
        else: 
            stype = self.sstype
        if get('landsearch'): landing = get('landsearch')
        else: landing = None
            
        if get('searchSites') == 'delete':
            del_search(unquote(get('cuvant')))
        elif get('searchSites') == 'edit':
            keyboard = xbmc.Keyboard(unquote(get('cuvant')))
            keyboard.doModal()
            keyword = keyboard.getText()
            if len(keyword) > 0:
                save_search(keyword)
                xbmc.executebuiltin("Container.Refresh")
        elif get('searchSites') == 'noua':
            keyboard = xbmc.Keyboard('')
            keyboard.doModal()
            if not keyboard.isConfirmed(): 
                xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=False)
                return 
            keyword = keyboard.getText().strip()
            if len(keyword) > 0: 
                save_search(keyword)
                self.get_searchsite(keyword, landing, stype=stype, params=params)
                xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
                return
            else:
                xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=False)
                return
        elif get('searchSites') == 'cuvant':
            cuvant_curat = unquote(get('cuvant'))
            if cuvant_curat.endswith(' (Film)'): cuvant_curat = cuvant_curat[:-7]
            if cuvant_curat.endswith(' (Serial)'): cuvant_curat = cuvant_curat[:-9]
            self.get_searchsite(cuvant_curat, landing, stype=stype, params=params)
        elif get('searchSites') == 'favorite':
            favs = get_fav()
            nofav = '1'
            if favs:
                listings = []
                for fav in favs[::-1]:
                    cm = []
                    if fav[0]:
                        fav_info = eval(fav[2])
                        if unquote(get('cuvant')).strip() in fav_info.get('nume').strip():
                            nofav = '0'
                            cm.append(self.CM('searchSites', 'cuvant', cuvant=unquote(get('cuvant')), container='1'))
                            self.getMetacm(fav_info.get('link'), fav_info.get('nume'), cm)
                            if self.watched({'watched': 'check', 'link': fav[0]}):
                                try: fav_info['info'].update({'playcount': 1, 'overlay': 7})
                                except: 
                                    fav_info['info'] = eval(str(fav_info['info']))
                                    fav_info['info'].update({'playcount': 1, 'overlay': 7})
                                cm.append(self.CM('watched', 'delete', fav_info.get('link')))
                            else:
                                fav_info['watched'] = 'check'
                                cm.append(self.CM('watched', 'save', fav_info.get('link'), params=str(fav_info)))
                            cm.append(self.CM('favorite', 'delete', fav[0], fav[1]))
                            names = fav_info.get('site')
                            if names in torrents.torrentsites: name = torrents.torrnames.get(names).get('nume')
                            elif names in streams.streamsites: name = streams.streamnames.get(names).get('nume')
                            else: name = 'indisponibil'
                            listings.append(self.drawItem(title = '[COLOR red]%s:[/COLOR] %s' % (name, fav[1]),
                                    action = 'OpenSite',
                                    link = fav_info,
                                    contextMenu = cm))
                            xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
                            
            if nofav == '1': self.get_searchsite(unquote(get('cuvant')), None, stype=stype, params=params)
        elif not get('searchSites'):
            log('[MRSP-DEBUG] A intrat in meniul principal de cautare (fara parametru searchSites).')
            
            if get('modalitate') == 'edit':
                log('[MRSP-DEBUG] Mod editare detectat.')
                getquery = unquote(get('query')) if get('query') else ''
                try:
                    getquery = re.sub(r'\[/?(?:B|I|COLOR.*?|UPPERCASE)\]', '', getquery)
                    getquery = re.sub(r'(?i)(?:www\s?\.\s?UIndex\s?\.\s?org|www\s?UIndex\s?org|Meteor|FileList|filelist\s?\.\s?io|filelist\s?io)', '', getquery)
                    getquery = re.sub(r'^[ \t\-\.\:]+', '', getquery).strip()
                except: pass
                
                keyboard = xbmc.Keyboard(getquery)
                keyboard.doModal()
                if not keyboard.isConfirmed(): 
                    log('[MRSP-DEBUG] Tastatura anulata.')
                    xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=False)
                    return 
                
                keyword = keyboard.getText().strip()
                if len(keyword) > 0: 
                    log('[MRSP-DEBUG] Cautare editata pornita pentru: %s' % keyword)
                    save_search(keyword)
                    self.get_searchsite(keyword, landing, stype=stype, params=params)
                    xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True)
                    return
                else:
                    xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=False)
                    return
            else:
                # === FIX MENIU PRINCIPAL ===
                log('[MRSP-DEBUG] Se construieste lista de istoric...')
                try:
                    listings = []
                    
                    # 1. Buton Căutare Nouă
                    param_new = params.copy()
                    param_new['searchSites'] = 'noua'
                    if get('landsearch'): param_new['landsearch'] = get('landsearch')
                    
                    listings.append(self.drawItem(title = '[B]Căutare nouă...[/B]',
                                          action = 'searchSites',
                                          link = param_new,
                                          image = search_icon))
                    
                    # 2. Istoric
                    cautari = get_search()
                    log('[MRSP-DEBUG] Intrari in istoric gasite: %s' % str(len(cautari) if cautari else 0))
                    
                    if cautari:
                        for cautare in cautari[::-1]:
                            try:
                                cm =[]
                                term_raw = unquote(cautare[0])
                                
                                # Curățăm pentru YouTube
                                clean_term = term_raw
                                if clean_term.endswith(' (Film)'): clean_term = clean_term[:-7]
                                if clean_term.endswith(' (Serial)'): clean_term = clean_term[:-9]
                                
                                new_params = params.copy()
                                new_params['cuvant'] = term_raw
                                new_params['searchSites'] = 'cuvant'
                                if get('landsearch'): new_params['landsearch'] = get('landsearch')
                                
                                cm.append(self.CM('searchSites', 'edit', cuvant=cautare[0]))
                                cm.append(self.CM('searchSites', 'delete', cuvant=cautare[0]))
                                if self.youtube == '1':
                                    cm.append(('Caută în Youtube', 'RunPlugin(%s?action=YoutubeSearch&url=%s)' % (sys.argv[0], quote(clean_term))))
                                
                                listings.append(self.drawItem(title = term_raw,
                                                  action = 'searchSites',
                                                  link = new_params,
                                                  image = search_icon,
                                                  contextMenu = cm))
                            except Exception as e_item:
                                log('[MRSP-ERROR] Eroare la un item din istoric: %s' % str(e_item))
                                continue

                    log('[MRSP-DEBUG] Se trimit %d elemente catre Kodi.' % len(listings))
                    xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
                    # FIX: cacheToDisc=False forțează reîmprospătarea listei
                    xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=True, cacheToDisc=False)
                    log('[MRSP-DEBUG] Director inchis cu succes.')
                    return

                except Exception as e:
                    log('[MRSP-ERROR] CRASH CRITIC in meniul de cautare: %s' % str(e))
                    import traceback
                    log(traceback.format_exc())
                    # Incercam sa inchidem directorul chiar si la eroare
                    xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=False)
                    return
        

    def get_searchsite(self, word, landing=None, stype='sites', params={}):
        import hashlib, json, re, os
        from resources.lib import PTN
        
        word_safe = ensure_str(word)
        md5key = hashlib.md5(word_safe.encode('utf-8')).hexdigest()
        cache_db = os.path.join(dataPath, '.s_cache_db.json')
        window = xbmcgui.Window(10000)
        
        # --- Citește baza de date cache ---
        cache_data = {}
        try:
            with open(cache_db, 'r') as f:
                cache_data = json.loads(f.read())
                if not isinstance(cache_data, dict): cache_data = {}
        except: pass
        
        # --- Curățare fișiere cache vechi (per-term) ---
        try:
            for f_name in os.listdir(dataPath):
                if f_name.startswith('.s_cache_') and f_name.endswith('.json') and f_name != '.s_cache_db.json':
                    try: os.remove(os.path.join(dataPath, f_name))
                    except: pass
                if f_name.startswith('.s_count_') and f_name.endswith('.txt'):
                    try: os.remove(os.path.join(dataPath, f_name))
                    except: pass
        except: pass
        
        # --- Limita maxim 50 intrări + curățare intrări mai vechi de 1 oră ---
        now = time.time()
        for k in list(cache_data.keys()):
            entry = cache_data.get(k)
            if isinstance(entry, dict) and now - entry.get('ts', 0) > 3600:
                del cache_data[k]
        if len(cache_data) > 50:
            sorted_keys = sorted(cache_data.keys(), key=lambda k: cache_data[k].get('ts', 0) if isinstance(cache_data.get(k), dict) else 0)
            for k in sorted_keys[:len(cache_data) - 50]:
                del cache_data[k]
        
        # --- Counter per term (odd=fresh, even=cache) ---
        entry = cache_data.get(md5key, {})
        call_count = entry.get('count', 0) + 1
        entry['count'] = call_count
        entry['ts'] = now
        cache_data[md5key] = entry
        
        gathereda, used_cache = [], False
        
        # Folosim cache doar la clickuri pare (2,4,6...)
        entry_data = entry.get('data') if isinstance(entry, dict) else None
        if entry_data and call_count % 2 == 0:
            try:
                if entry_data: gathereda = entry_data; used_cache = True
            except: pass
        
        if not used_cache:
            word_clean = word.replace(':', '').replace('-', ' ')
            # save_search(unquote(word))
            
            # --- SCANARE INITIALĂ ---
            if landing:
                result = {landing : getattr(torrents, landing)().cauta(word_clean)}
            else:
                result = thread_me(__alltr__, word_clean, 'cautare', word=word_clean)
            
            def process_results(res_dict):
                temp_list = []
                items_map = res_dict.iteritems() if hasattr(res_dict, 'iteritems') else res_dict.items()
                for sait, res_data in items_map:
                    if res_data and len(res_data) > 1 and res_data[2]:
                        for build in res_data[2]:
                            temp_list.append((build.get('nume'), build.get('legatura'), build.get('imagine'), build.get('switch'), build.get('info'), res_data[0], res_data[1]))
                return temp_list

            gathereda = process_results(result)

            # --- FALLBACK: Dacă nu s-a găsit nimic după ID, încercăm după TITLU CURAT ---
            if not gathereda and not landing:
                log('[MRSP-SEARCH] Niciun rezultat după ID. Încercare fallback după Titlu...')
                # Scoatem doar titlul fără caractere speciale
                title_fallback = re.sub(r'\(.*?\)|\[.*?\]', '', unquote(word)).strip()
                result_fb = thread_me(__alltr__, title_fallback, 'cautare', word=title_fallback)
                gathereda = process_results(result_fb)

            if gathereda:
                entry['data'] = gathereda
                cache_data[md5key] = entry
        
        # --- Salvare DB (counter + data) ---
        if True:  # always save to persist counters
            try:
                with open(cache_db, 'w') as f:
                    f.write(json.dumps(cache_data))
            except Exception as e:
                log('[CACHE] Eroare salvare cache: %s' % str(e))

# === START MODIFICARE: FILTRARE INTELIGENTĂ (PERMITE SD DOAR PE TRACKERE RO) ===
# === FILTRARE HD/4K + NO JUNK ===
        filtered_results = []
        junk_patt = r'(?i)\b(cam|camrip|hdts|hdtc|ts|telesync|scr|screener|preair|clip|preview|tc|hc|dvdscr|vhs|3d|3-d)\b'
 
        for item in gathereda:
            name    = item[0]
            site_id = item[5]
            item_info = item[4] if len(item) > 4 and isinstance(item[4], dict) else {}
 
            # Sărim itemele de navigare
            if any(x in name for x in ['Next', 'Pagina', '>>']):
                continue
            # Sărim junk-ul
            if re.search(junk_patt, name):
                continue
 
            # ── AIO Streams: bypass complet la filtrul de rezoluție ──────────
            # AIO face propria selecție (debrid/cached), nu filtrăm noi
            if site_id == 'aiostreams' or item_info.get('aio_bypass_filter'):
                filtered_results.append(item)
                continue
            # ────────────────────────────────────────────────────────────────
 
            # ── Trackere RO: acceptăm orice calitate ────────────────────────
            is_ro_tracker = site_id in ['filelist', 'speedapp', 'seedfile', 'yts']
            if is_ro_tracker:
                filtered_results.append(item)
                continue
            # ────────────────────────────────────────────────────────────────
 
            # ── Restul: cerem minim 720p ─────────────────────────────────────
            check_text = (name + ' ' + str(item_info.get('Genre', ''))).upper()
            res_score = 0
            if any(x in check_text for x in ['2160P', '4K', 'UHD']):
                res_score = 3
            elif '1080P' in check_text:
                res_score = 2
            elif '720P' in check_text:
                res_score = 1
 
            if res_score > 0:
                filtered_results.append(item)
# === SFÂRȘIT MODIFICARE ===

        # Dacă după toate filtrele nu avem nimic, afișăm notificare și ieșim
        if not filtered_results:
            xbmcgui.Dialog().notification('[B][COLOR FFFDBD01]MRSP Lite[/COLOR][/B]', 'Nu au fost găsite surse HD/4K', xbmcgui.NOTIFICATION_INFO, 4000)
            xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=False)
            return

        def adv_sort(item):
            sid, nm = item[5], item[0]
            # Preluăm info pentru a vedea dacă e Cached
            item_info = item[4] if len(item) > 4 and isinstance(item[4], dict) else {}
            is_cached = item_info.get('is_cached', False)
            
            # Grupa 0 (Prioritate): Filelist, Speedapp, YTS ȘI AIO Cached
            if sid in ['filelist', 'speedapp', 'seedfile', 'yts'] or (sid == 'aiostreams' and is_cached):
                is_prio = 0
            else:
                is_prio = 1
            
            # Scor Rezolutie: 4K=3, 1080p=2, 720p=1, SD=0
            r_score = 0
            nm_upper = nm.upper()
            if any(x in nm_upper for x in ['2160P', '4K', 'UHD']): r_score = 3
            elif '1080P' in nm_upper: r_score = 2
            elif '720P' in nm_upper: r_score = 1
            
            # Scor Marime (GB)
            size_score = 0.0
            try:
                # Încearcă din info_dict['Size'] (ex: "4.73 GB") — pentru AIO
                size_str_raw = ''
                if len(item) > 4 and isinstance(item[4], dict):
                    size_str_raw = str(item[4].get('Size') or item[4].get('size') or '')
 
                # Fallback: din numele torrentului
                if not size_str_raw:
                    size_str_raw = nm
 
                m = re.search(r'(\d+(?:[.,]\d+)?)\s*(GB|MB|TB)', size_str_raw, re.IGNORECASE)
                if m:
                    val = float(m.group(1).replace(',', '.'))
                    unit = m.group(2).upper()
                    if unit == 'TB': size_score = val * 1024
                    elif unit == 'GB': size_score = val
                    elif unit == 'MB': size_score = val / 1024
            except: pass

            return (is_prio, -r_score, -size_score)

        sorted_all = sorted(filtered_results, key=adv_sort)

# === METADATA FIX ===
        found_meta = {'Title': unquote(word)}
        # MODIFICARE: Initializam si logo_v pentru a evita UnboundLocalError
        poster_v, fanart_v, plot_v, logo_v = '', '', '', ''
        show_title_v, ep_name_v = '', ''
        # SFARSIT MODIFICARE
        
        p_info_str = window.getProperty('mrsp.playback.info')
        p_data = json.loads(p_info_str) if p_info_str else {}
        tid = p_data.get('tmdb_id') or params.get('tmdb_id')
        imdb_id = p_data.get('imdb_id') or p_data.get('imdbnumber') or params.get('imdb_id')
        
        if str(tid).lower() in ('none', 'null', '', '_'): tid = None
        if str(imdb_id).lower() in ('none', 'null', '', '_'): imdb_id = None
        
        # === START MODIFICARE: Logica de detectie tip media (Film/Serial) ===
        season = p_data.get('season') or params.get('season')
        episode = p_data.get('episode') or params.get('episode')
        
        if not season:
            se_match = re.search(r'(?i)S(\d+)\.?E(\d+)', unquote(word))
            if se_match: season, episode = se_match.group(1), se_match.group(2)
            
        is_tv = (p_data.get('mediatype') in ['episode', 'tv', 'tvshow'] or 
                 'showname' in str(params) or season is not None)
        
        api_key = tmdb_key()

        # 1. Daca avem IMDb dar nu TMDb -> Convertim
        if not tid and imdb_id and str(imdb_id).startswith('tt'):
            try:
                url_find = 'https://api.themoviedb.org/3/find/%s?api_key=%s&external_source=imdb_id' % (imdb_id, api_key)
                res_f = fetchData(url_find, rtype='json')
                if res_f:
                    if res_f.get('movie_results'): 
                        tid = res_f['movie_results'][0]['id']
                        is_tv = False
                    elif res_f.get('tv_results'): 
                        tid = res_f['tv_results'][0]['id']
                        is_tv = True
            except: pass
            
# 2. Daca NU avem niciun ID -> Cautam dupa nume (Fallback suprem)
        if not tid and not imdb_id:
            try:
                clean_title = unquote(word)
                year_search = None
                
                # Extragem anul din titlu (ex: "Zootopia 2 2025")
                y_match = re.search(r'\b(19|20\d{2})\b', clean_title)
                if y_match:
                    year_search = y_match.group(1)
                    clean_title = clean_title.replace(year_search, '').strip()
                
                # Curatam paranteze sau alte reziduuri
                clean_title = re.sub(r'\(.*?\)', '', clean_title).strip()
                
                search_url = 'https://api.themoviedb.org/3/search/%s?api_key=%s&query=%s' % ('tv' if is_tv else 'movie', api_key, quote(clean_title))
                if year_search: 
                    # Pentru seriale folosim first_air_date_year, pentru filme year
                    param_year = '&first_air_date_year=%s' if is_tv else '&year=%s'
                    search_url += param_year % year_search
                
                s_data = fetchData(search_url, rtype='json')
                if s_data and s_data.get('results'):
                    # Luam primul rezultat
                    res = s_data['results'][0]
                    tid = str(res['id'])
                    log('[MRSP-SEARCH] ID Recuperat din nume ("%s" %s) -> TMDb: %s' % (clean_title, year_search or '', tid))
                    
                    # Daca am gasit TMDb ID, incercam sa luam si IMDb ID
                    try:
                        ext_url = 'https://api.themoviedb.org/3/%s/%s/external_ids?api_key=%s' % ('tv' if is_tv else 'movie', tid, api_key)
                        ext_data = fetchData(ext_url, rtype='json')
                        if ext_data and ext_data.get('imdb_id'):
                            imdb_id = ext_data['imdb_id']
                            log('[MRSP-SEARCH] IMDb ID recuperat: %s' % imdb_id)
                    except: pass
                    
            except Exception as e:
                log('[MRSP-SEARCH] Eroare la recuperarea ID-ului din nume: %s' % str(e))
        # =================================================

        if tid:
# === START MODIFICARE ===
            try:
                m_type = 'tv' if is_tv else 'movie'
                
                # 1. PRELUĂM IMAGINILE DE BAZĂ (SERIAL SAU FILM) ȘI PLOT-UL DEFAULT
                url_base = 'https://api.themoviedb.org/3/%s/%s?api_key=%s&language=ro-RO&append_to_response=images&include_image_language=ro,en,null' % (m_type, tid, api_key)
                base_d = fetchData(url_base, rtype='json')
                
                if base_d:
                    if base_d.get('overview'): plot_v = base_d['overview']
                    if not imdb_id: imdb_id = base_d.get('imdb_id')
                    # FIX: Salvăm titlul serialului/filmului
                    show_title_v = base_d.get('name') or base_d.get('title') or ''
                    
                    # FIX: Fallback plot EN dacă RO lipsește
                    if not plot_v:
                        url_en = 'https://api.themoviedb.org/3/%s/%s?api_key=%s&language=en-US' % (m_type, tid, api_key)
                        en_d = fetchData(url_en, rtype='json')
                        if en_d and en_d.get('overview'):
                            plot_v = en_d['overview']
                    # FIX: Salvăm titlul serialului/filmului pentru afișare corectă în player
                    show_title_v = base_d.get('name') or base_d.get('title') or ''
                    
                    imgs = base_d.get('images', {})
                    
                    def get_best_img(img_list):
                        if not img_list: return None
                        # Sortăm după rating pentru a o alege pe cea mai bună
                        img_list = sorted(img_list, key=lambda x: x.get('vote_average', 0), reverse=True)
                        for l in ['ro', None, 'en']:
                            for item in img_list:
                                iso = item.get('iso_639_1')
                                if l is None:
                                    if iso is None or str(iso).lower() in ['xx', 'zxx', 'null', 'none']: 
                                        return item['file_path']
                                elif str(iso).lower() == l: 
                                    return item['file_path']
                        # Dacă nu găsim RO, Neutru sau EN, dăm prima variantă
                        return img_list[0]['file_path']

                    # Poster (al Serialului sau Filmului)
                    best_poster = get_best_img(imgs.get('posters', []))
                    if best_poster: poster_v = 'https://image.tmdb.org/t/p/w500' + best_poster
                    elif base_d.get('poster_path'): poster_v = 'https://image.tmdb.org/t/p/w500' + base_d['poster_path']
                    
                    # Logo (al Serialului sau Filmului) - Doar format PNG (Kodi nu suportă .svg pentru clearlogo)
                    png_logos = [l for l in imgs.get('logos', []) if l.get('file_path', '').lower().endswith('.png')]
                    best_logo = get_best_img(png_logos)
                    if best_logo: logo_v = 'https://image.tmdb.org/t/p/w500' + best_logo
                    
                    # Fanart (al Serialului sau Filmului)
                    best_fanart = get_best_img(imgs.get('backdrops', []))
                    if best_fanart: fanart_v = 'https://image.tmdb.org/t/p/original' + best_fanart
                    elif base_d.get('backdrop_path'): fanart_v = 'https://image.tmdb.org/t/p/original' + base_d['backdrop_path']

                # 2. DACĂ E EPISOD, SUPRASCRIEM DOAR PLOT-UL
                if is_tv and season and episode:
                    ep_url = 'https://api.themoviedb.org/3/tv/%s/season/%s/episode/%s?api_key=%s&language=ro-RO' % (tid, season, episode, api_key)
                    ep_d = fetchData(ep_url, rtype='json')
                    
                    # Salvăm plot RO dacă există
                    ep_plot_ro = ep_d.get('overview') if ep_d else ''
                    ep_name_ro = ep_d.get('name') if ep_d else ''
                    
                    # Fallback pe engleză dacă episodul nu are descriere în română
                    ep_url_en = 'https://api.themoviedb.org/3/tv/%s/season/%s/episode/%s?api_key=%s&language=en-US' % (tid, season, episode, api_key)
                    ep_d_en = fetchData(ep_url_en, rtype='json')
                    
                    if ep_plot_ro:
                        plot_v = ep_plot_ro
                    elif ep_d_en and ep_d_en.get('overview'):
                        plot_v = ep_d_en['overview']
                    
                    # Nume episod: RO prioritar, fallback EN
                    if ep_name_ro:
                        ep_name_v = ep_name_ro
                    elif ep_d_en and ep_d_en.get('name'):
                        ep_name_v = ep_d_en['name']

            except Exception as e:
                log('[MRSP-SEARCH] Eroare preluare metadate TMDb: %s' % str(e))
# === SFÂRȘIT MODIFICARE ===

        if plot_v: plot_v = unquote(str(plot_v)).replace('%2C', ',').replace('%3A', ':').replace('%27', "'")
        if not poster_v:
            for k in ('Poster', 'poster', 'thumb'):
                if p_data.get(k) and str(p_data[k]).startswith('http'): poster_v = p_data[k]; break
        
        found_meta.update({
            'Poster': poster_v or os.path.join(ROOT, 'icon.png'), 
            'Plot': plot_v or 'Fără descriere.', 
            'Fanart': fanart_v or poster_v or '', 
            'ClearLogo': logo_v or '',
            'tmdb_id': tid,
            'imdb_id': imdb_id,
            'Season': season,
            'Episode': episode
        })

        # --- AFIȘARE POV ---
        curr_p, per_p = 1, 500
        
        # === MODIFICARE AICI: LINIA MAGICĂ pt tmdb helper json===
        # Adaugă această linie fix înainte de bucla while sau înainte de win.doModal()
        # Asta previne crearea paginii goale și erorile de navigare la "Back"
        xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=False, cacheToDisc=False)
        # =====================================
        
        while True:
            start_idx = (curr_p - 1) * per_p
            gathered_slice = list(sorted_all[start_idx:start_idx + per_p])
            if not gathered_slice: break
            if len(sorted_all) > start_idx + per_p:
                next_item = ('[B][COLOR orange]>>> PAGINA URMATOARE (%d ramase) >>>[/COLOR][/B]' % (len(sorted_all)-(start_idx+per_p)), 'next_page_action', next_icon, 'Paginare', {}, 'system', 'Paginare')
                gathered_slice.append(next_item)

            from resources.lib.windows.results_window import ResultsWindow
            win = ResultsWindow('results.xml', ROOT, 'Default', '1080i', results=gathered_slice, meta=found_meta)
            win.doModal()
            selected_json = win.get_selected()
            del win

            if not selected_json:
                if curr_p > 1: curr_p -= 1; continue
                else: break
                
            sel = json.loads(selected_json)
            if sel.get('site') == 'system': curr_p += 1; continue
            
################################ MODIFICARE START: INTERCEPTEAZA CAUTARE VARIANTE ################################
            if sel.get('special_action') == 'search_variants':
                q = sel.get('search_query')
                # Deschidem o noua cautare pe baza titlului ales
                xbmc.executebuiltin('Container.Update(%s?action=searchSites&modalitate=edit&query=%s&Stype=%s)' % (sys.argv[0], quote(q), self.sstype))
                return
################################# MODIFICARE END ###############################################################
            
            if not sel.get('info'): sel['info'] = {}
            if isinstance(sel['info'], dict):
                # ADAUGĂ ClearLogo AICI:
                sel['info'].update({'Poster': poster_v, 'Fanart': fanart_v, 'Plot': plot_v, 'ClearLogo': logo_v, 'tmdb_id': tid, 'imdb_id': imdb_id})
                if season: sel['info']['Season'] = season
                if episode: sel['info']['Episode'] = episode
                # FIX: Adăugăm TVShowTitle și EpisodeName pentru afișare corectă în player
                if show_title_v: sel['info']['TVShowTitle'] = show_title_v
                if ep_name_v: sel['info']['EpisodeName'] = ep_name_v

            self.OpenSite({'site': sel['site'], 'link': sel['link'], 'switch': sel['switch'], 'nume': sel['nume'], 'info': sel['info'], 'favorite': 'check', 'watched': 'check', 'tmdb_id': tid, 'imdb_id': imdb_id, 'from_search': True})
            return

        
 # SFARSIT FIX
                
        
    def CM(self, action, subaction=None, url=None, nume=None, params=None, norefresh=None, cuvant=None, container=None, imdb=None):
        text = action
        if action == 'favorite' and subaction == 'delete': text = 'Șterge din Torrente Favorite'
        elif action == 'favorite' and subaction == 'save': text = 'Adaugă la Torrente Favorite'
        elif action == 'watched' and subaction == 'delete': text = 'Șterge din istoric'
        elif action == 'watched' and subaction == 'save': text = 'Marchează ca vizionat'
        elif action == 'searchSites' and subaction == 'delete': text = 'Șterge din căutări'
        elif action == 'searchSites' and subaction == 'edit': text = 'Modifică'
        elif action == 'searchSites' and subaction == 'cuvant': text = 'Caută pe site-uri'
        # === ADAUGARE PENTRU ISTORICUL NOU TMDB ===
        elif action == 'tmdbSearchMenu' and subaction == 'delete': text = 'Șterge din căutări'
        elif action == 'tmdbSearchMenu' and subaction == 'edit': text = 'Modifică'
        # ==========================================
        elif action == 'disableSite' and subaction == 'enable': text = 'Activează'
        elif action == 'disableSite' and subaction == 'disable': text = 'Dezactivează'
        elif action == 'markTrakt' and subaction == 'watched': text = 'Marchează ca văzut în Trakt'
        elif action == 'markTrakt' and subaction == 'delete': text = 'Sterge show din Trakt'
        elif action == 'getMeta': text = 'MetaInfo %s' % subaction
        cm = (text, '%s(%s?action=%s%s%s%s%s%s%s%s,)' % ('Container.Update' if container else 'RunPlugin',
                                                                   sys.argv[0],
                                                                   action,
                                                                   '&' + action + '=' + subaction if subaction else '',
                                                                   '&' + action + 'link=' + quote(url) if url else '',
                                                                   '&nume=' + quote(nume) if nume else '',
                                                                   '&detalii=' + quote(str(params)) if params else '',
                                                                   '&norefresh=1' if norefresh else '',
                                                                   '&cuvant=' + quote(cuvant) if cuvant else '',
                                                                   '&imdb=' + quote(imdb) if imdb else ''))
        return cm
        
    def drawItem(self, **kwargs):
        get = kwargs.get
        title = get('title')
        action = get('action')
        link = get('link')
        image = get('image')
        
        is_search = action in ['searchSites', 'get_searchsite']
        
        # MODIFICARE: Respectam parametrul isFolder daca este transmis explicit
        if get('isFolder') is not None:
            isFolder = get('isFolder')
        else:
            # Comportament default
            isFolder = True
            if is_search: isFolder = False
            
        if str(isFolder) == 'False': isFolder = False
        
        contextMenu = get('contextMenu')
        replaceMenu = get('replaceMenu') or True
        action2 = get('action2')
        fileSize = get('fileSize')
        isPlayable = get('isPlayable') or False
        
        if not image or image == '': 
            image = os.path.join(__settings__.getAddonInfo('path'), 'resources', 'media', 'video.png')
        
        fanart = image
        torrent = False
        outside = False
        info = {}

        if isinstance(link, dict):
            link_url = ''
            if link.get('categorie'):
                link_url = '%s&%s=%s' % (link_url, 'categorie', link.get('categorie'))
            else:
                for key in link.keys():
                    if link.get(key) is not None:
                        val = link.get(key)
                        if isinstance(val, dict):
                            try: val['imdbnumber'] = val.pop('imdb')
                            except: pass
                            link_url += '&%s=%s' % (key, quote(str(val)))
                        else:
                            link_url += '&%s=%s' % (key, quote(str(val)))
                            if key == 'switch' and val == 'play': isFolder = False
                            if key == 'switch' and val == 'torrent_links': 
                                isFolder = False
                                torrent = True
                            if key == 'switch' and val == 'playoutside': 
                                isFolder = False
                                outside = True
            
            raw_info = link.get('info')
            if raw_info:
                try:
                    if py3:
                        if isinstance(raw_info, str): info = eval(raw_info)
                        else: info = raw_info
                    else:
                        if isinstance(raw_info, basestring): info = eval(str(raw_info))
                        else: info = raw_info
                    
                    if isinstance(info, dict):
                        if info.get('Poster'): image = info.get('Poster')
                        fanart = info.get('Fanart') or image
                except: info = {}
            
            url = '%s?action=%s' % (sys.argv[0], action) + link_url
            if torrent and contextMenu: contextMenu = play_variants(contextMenu, url)
        else:
            info = {"Title": title, "Plot": title}
            if not isFolder and fileSize: info['size'] = fileSize
            url = '%s?action=%s&url=%s' % (sys.argv[0], action, quote(link))
        
        if action2: url += '&url2=%s' % quote(ensure_str(action2))
        
        listitem = xbmcgui.ListItem(title)
        
        art_dict = {'icon': image, 'thumb': image, 'poster': image, 'fanart': fanart}
        clearlogo = info.get('ClearLogo') or info.get('clearlogo') if info else None
        if clearlogo:
            art_dict['clearlogo'] = clearlogo
        listitem.setArt(art_dict)

        infog = info.copy() if info else {}
        
        # === START MODIFICARE: CURĂȚARE PLOT PENTRU TRENDING / SEZOANE ===
        if infog.get('Plot'):
            p_tmp = unquote(str(infog['Plot']))
            infog['Plot'] = p_tmp.replace('%2C', ',').replace('%3A', ':').replace('%27', "'")
        # === SFÂRȘIT MODIFICARE =========================================

        if infog:
            unique_ids = {}
            imdb_val = infog.get('imdb_id') or infog.get('imdb') or infog.get('IMDBNumber')
            if imdb_val:
                imdb_str = str(imdb_val)
                if not imdb_str.startswith('tt') and imdb_str.isdigit(): imdb_str = 'tt' + imdb_str
                unique_ids['imdb'] = imdb_str
            
            if infog.get('tmdb_id'): unique_ids['tmdb'] = str(infog.get('tmdb_id'))
            if infog.get('tvdb_id'): unique_ids['tvdb'] = str(infog.get('tvdb_id'))
            
            my_mediatype = infog.get('mediatype')
            if not my_mediatype:
                if 'Episode' in infog: my_mediatype = 'episode'
                elif 'Season' in infog: my_mediatype = 'season'
                elif 'TVShowTitle' in infog: my_mediatype = 'tvshow'
                else: my_mediatype = 'movie'

# ===== NOU: APLICARE BIFĂ TRAKT BLINDATĂ ȘI MENIU CONTEXTUAL DINAMIC =====
            try:
                t_check = infog.get('tmdb_id') or infog.get('tmdb')
                i_check = infog.get('imdb_id') or infog.get('imdb') or infog.get('IMDBNumber')
                
                # Fortează mediatype dacă lipsește
                my_mt = my_mediatype
                if not my_mt:
                    if 'Episode' in infog or 'episode' in infog: my_mt = 'episode'
                    elif 'Season' in infog or 'season' in infog: my_mt = 'season'
                    else: my_mt = 'movie'

                s_val = infog.get('Season') or infog.get('season')
                e_val = infog.get('Episode') or infog.get('episode')
                ep_cnt = infog.get('episode_count')

                if t_check or i_check:
                    pc = self._check_trakt_playcount(t_check, i_check, my_mt, s_val, e_val, ep_cnt)
                    if pc == 1:
                        infog['playcount'] = 1
                    
                    # --- MENIU CONTEXTUAL DINAMIC TRAKT ---
                    if contextMenu is None:
                        contextMenu = []
                    elif not isinstance(contextMenu, list):
                        contextMenu = list(contextMenu)
                        
                    trakt_params = {
                        'mediatype': my_mt,
                        'tmdb': t_check,
                        'imdb': i_check,
                        'season': s_val,
                        'episode': e_val
                    }
                    
                    if pc == 1:
                        contextMenu.append(('[B][COLOR pink]Trakt: Marcare ca [COLOR FFFF4444]nevizionat[/COLOR][/B]', 'RunPlugin(%s?action=markTrakt&markTrakt=unwatched&detalii=%s)' % (sys.argv[0], quote(str(trakt_params)))))
                    else:
                        contextMenu.append(('[B][COLOR pink]Trakt: Marcare ca [COLOR cyan]vizionat[/COLOR][/B]', 'RunPlugin(%s?action=markTrakt&markTrakt=watched&detalii=%s)' % (sys.argv[0], quote(str(trakt_params)))))

            except Exception as ex:
                log("### [MRSP-DRAW] Crash la bifa Trakt / Meniu: %s" % str(ex))
            # ===============================================

            try:
                video_tag = listitem.getVideoInfoTag()
                if unique_ids: video_tag.setUniqueIDs(unique_ids)
                if my_mediatype: video_tag.setMediaType(my_mediatype)
                if infog.get('Title'): video_tag.setTitle(ensure_str(infog['Title']))
                # Adaugă după linia: listitem = xbmcgui.ListItem(title)
                # respectiv în blocul try de la ~linia 4901, după setTitle:
                clean_title = infog.get('Title') or infog.get('TVShowTitle') or title
                # FIX: Nu suprascriem eticheta Kodi dacă titlul trimis conține deja culori!
                if clean_title and clean_title != title and '[COLOR' not in str(title).upper():
                    listitem.setLabel(clean_title)
                if infog.get('Plot'): video_tag.setPlot(ensure_str(infog['Plot']))
                
                if infog.get('Year'): 
                    try: video_tag.setYear(int(infog['Year']))
                    except: pass
                if infog.get('Duration'): 
                    try: video_tag.setDuration(int(infog['Duration']))
                    except: pass
                if infog.get('Premiered'): 
                    video_tag.setPremiered(str(infog['Premiered']))
                if infog.get('Rating'):
                    try: video_tag.setRating(float(infog['Rating']))
                    except: pass
                
                if infog.get('Genre'):
                    g = infog['Genre']
                    video_tag.setGenres(g if isinstance(g, list) else [x.strip() for x in str(g).split(',')])
                
                if infog.get('TVShowTitle'): video_tag.setTvShowTitle(ensure_str(infog['TVShowTitle']))
                if infog.get('Season'): 
                    try: video_tag.setSeason(int(infog['Season']))
                    except: pass
                if infog.get('Episode'): 
                    try: video_tag.setEpisode(int(infog['Episode']))
                    except: pass
                
                if infog.get('playcount'): 
                    try: video_tag.setPlaycount(int(infog['playcount']))
                    except: pass
                    infog['PlayCount'] = int(infog['playcount'])
                
                # Resume check for half-circle overlay (skip if already fully watched)
                if not infog.get('playcount'):
                    try:
                        _r_tmdb = infog.get('tmdb_id') or infog.get('tmdb')
                        _r_imdb = infog.get('imdb_id') or infog.get('imdb') or infog.get('IMDBNumber')
                        _r_s = infog.get('Season') or infog.get('season')
                        _r_e = infog.get('Episode') or infog.get('episode')
                        _r_id = ''
                        if _r_s is not None and _r_e is not None:
                            if _r_tmdb: _r_id = 'tmdb_%s_S%02dE%02d' % (_r_tmdb, int(_r_s), int(_r_e))
                            elif _r_imdb: _r_id = 'imdb_%s_S%02dE%02d' % (_r_imdb, int(_r_s), int(_r_e))
                        elif _r_tmdb or _r_imdb:
                            if _r_tmdb: _r_id = 'tmdb_%s_movie' % _r_tmdb
                            elif _r_imdb: _r_id = 'imdb_%s_movie' % _r_imdb
                        if _r_id:
                            _r_elapsed, _r_total = get_resume_time(_r_id)
                            if _r_elapsed > 0 and _r_total > 0:
                                video_tag.setResumePoint(float(_r_elapsed), float(_r_total))
                    except Exception:
                        pass
                
                if not isFolder:
                    listitem.setContentLookup(False)
                    if (isPlayable or outside): listitem.setProperty('isPlayable', 'true')
                    
            except Exception as e:
                # AICI VEDEM DE FAPT EROAREA REALA CARE NE GOLIT LISTELE!
                import traceback
                log("### [MRSP-DRAW] CRASH in setarea InfoTagVideo! Motiv: %s" % str(e))
                log("### [MRSP-DRAW] Traceback: %s" % traceback.format_exc())
                
                # Fallback pentru Kodi vechi
                try:
                    listitem.setInfo(type='Video', infoLabels=infog)
                    if not isFolder and (isPlayable or outside): listitem.setProperty('isPlayable', 'true')
                except Exception as e2:
                    log("### [MRSP-DRAW] CRASH TOTAL in Fallback setInfo! %s" % str(e2))
        
        if contextMenu:
            try: listitem.addContextMenuItems(contextMenu, replaceItems=1 if replaceMenu else 0)
            except: listitem.addContextMenuItems(contextMenu, replaceItems=replaceMenu)
                
        return (url, listitem, isFolder)
        

    def getParameters(self, parameterString):
        commands = {}
        splitCommands = parameterString[parameterString.find('?') + 1:].split('&')
        for command in splitCommands:
            if (len(command) > 0):
                splitCommand = command.split('=')
                if (len(splitCommand) > 1):
                    name = splitCommand[0]
                    value = splitCommand[1]
                    commands[name] = value
        return commands

    def executeAction(self, params={}):
        #log(params)
        get = params.get
        if hasattr(self, get("action")):
            getattr(self, get("action"))(params)
        else:
            if self.sstype == 'torrs':
                self.TorrentsMenu()
            elif self.sstype == 'sites' or self.sstype == 'both':
                self.sectionMenu()

    def localize(self, string):
        return string
    
    def Trailercnmg(self, params={}):
        playTrailerCnmg(params)
        
    def GetTrailerimdb(self, params={}):
        getTrailerImdb(params)
    
    def OpenT(self, params={}):
        openTorrent(params)
    
    def YoutubeSearch(self, params={}):
        nume = params.get('url')
        from resources.lib import PTN
        getquery = re.sub(r'\[COLOR.+?\].+?\[/COLOR\]|\[.*?\]', '', unquote(nume))
        getquery = re.sub(r'\.', ' ', getquery)
        parsed = PTN.parse(getquery)
        if parsed.get('title'):
            xbmc.executebuiltin('Container.Update(plugin://plugin.video.youtube/kodion/search/query/?q=%s)' % (quote(parsed.get('title'))))
        else: return ''
    
    def CleanDB(self, params={}):
        clean_database()

    def ClearAllResume(self, params={}):
        try:
            from sqlite3 import dbapi2 as database
        except:
            from pysqlite2 import dbapi2 as database
        
        dialog = xbmcgui.Dialog()
        ret = dialog.yesno('[B][COLOR FFFDBD01]MRSP Lite[/COLOR][/B]', 
                           'Vrei să ștergi [B][COLOR red]TOATE[/COLOR][/B] punctele de resume?\n\nAceastă acțiune nu poate fi anulată.')
        if ret:
            try:
                dbcon = database.connect(addonCache)
                dbcur = dbcon.cursor()
                dbcur.execute("SELECT count(*) FROM resume")
                count = dbcur.fetchone()[0]
                dbcur.execute("DELETE FROM resume")
                try: dbcur.execute("VACUUM")
                except: pass
                dbcon.commit()
                showMessage('[B][COLOR FFFDBD01]MRSP Lite[/COLOR][/B]', '[B][COLOR red]%d puncte de resume șterse[/COLOR][/B]' % count, forced=True)
            except Exception as e:
                log('[MRSP-CLEAR-ALL] Eroare: %s' % str(e))

    def RepairDB(self, params={}):
        from resources.functions import repair_watched_db
        dialog = xbmcgui.Dialog()
        ret = dialog.yesno('[B][COLOR FFFDBD01]MRSP Lite[/COLOR][/B]', 
                           'Vrei să repari baza de date?\n\nSe vor șterge intrările corupte, duplicate și resume-urile finalizate.')
        if ret:
            result = repair_watched_db()
            if result:
                msg = ('Watched: %d → %d\nResume: %d → %d\nȘterse: %d' % (
                    result['before_watched'], result['after_watched'],
                    result['before_resume'], result['after_resume'],
                    result['deleted']))
                dialog.ok('[B][COLOR FFFDBD01]MRSP Lite[/COLOR][/B]', msg)
            else:
                dialog.ok('[B][COLOR FFFDBD01]MRSP Lite[/COLOR][/B]', 'Eroare la reparare. Verifică log-ul.')

    def internTorrentBrowser(self, params={}):
        from torrent2http import s
        if s.role == 'client' and (not s.mrsprole):
            try: values = params.iteritems()
            except: values = params.items()
            for key, value in values:
                if '0.0.0.0' in value:
                    params[key] = value.replace('0.0.0.0', s.remote_host)
        listings = []
        menu, dirs = [], []
        contextMenustring = 'RunPlugin(%s)' % ('%s?action=%s&modify=%s') % (sys.argv[0], 'internTorrentBrowser', '%s')
        get = params.get
        if not get('url'):
            if get('modify'):
                try:
                    requests.head(unquote(get('modify')))
                except: pass
                if 'stopanddelete' in unquote(get('modify')):
                    resume = get('resume_file')
                    if resume and resume != 'false':
                        resume = unquote(resume)
                        try: xbmcvfs.delete(resume)
                        except: pass
                return
            else:
                procs_started = check_torrent2http()
                if procs_started:
                    for resume_file, proc_started in procs_started:
                        try:
                            data = requests.get('http://%s/status' % proc_started).json()
                        except:
                            showMessage('Atentie', 'Ai un process la care nu ma pot conecta, restarteaza kodi sau aparatul', forced=True)
                            data = {}
                        folder = True
                        name = data.get('name')
                        popup = []
                        status = ' '
                        d_stat = data.get('state_str')
                        ses_stat = data.get('session_status')
                        progres = data.get('progress')
                        img = ''
                        info = {}
                        link = 'http://%s/' % proc_started
                        resume_file = resume_file if not resume_file in ['false', ''] else 'false'
                        if d_stat == 'finished':
                            status = TextBB('[%.1f%%]' % (float(progres) * 100))
                            status += TextBB(' [||] ', 'b')
                        elif d_stat == 'seeding':
                            status = TextBB('[%.1f%%]' % (float(progres) * 100))
                            status += TextBB(' [U] ', 'b')
                            img = os.path.join(ROOT, 'resources', 'media', 'upload-icon.png')
                        elif d_stat == 'downloading':
                            status = TextBB('[%.1f%%]' % (float(progres) * 100))
                            status += TextBB(' [D] ', 'b')
                            img = os.path.join(ROOT, 'resources', 'media', 'download-icon.png')
                        elif d_stat in ('queued_for_checking', 'checking_files', 'downloading_metadata', 'allocating', 'checking_resume_data'):
                            status = TextBB(' [><] ', 'b')
                        if ses_stat == 'paused':
                            status = TextBB('[%.1f%%]' % (float(progres) * 100))
                            status += TextBB(' [Stopped] ', 'b')
                        info = {'Title': name, 'Plot': '%s %s %s' % (name, d_stat, ses_stat), 'Poster': img}
                        if ses_stat == 'running':
                            popup.append(('Pause', contextMenustring % '%sstop' % quote(link)))
                        else:
                            popup.append(('Resume', contextMenustring % '%sresume' % quote(link)))
                        if d_stat == 'finished':
                            popup.append(('Start torrent', contextMenustring % quote('%spriority?index=%s&priority=%s' % (link, '0', '9999'))))
                        popup.append(('Stop', contextMenustring % '%sshutdown' % quote(link)))
                        popup.append(('Stop and force remove files', contextMenustring % ('%s&resume_file=%s' % (quote('%sstopanddelete' % link), quote(resume_file)))))
                        listings.append(self.drawItem(title = '%s %s' % (status, name),
                                        action = 'internTorrentBrowser',
                                        link = {'url': link, 'info': info},
                                        image = img,
                                        isFolder = folder,
                                        replaceMenu = 'True',
                                        contextMenu = popup,
                                        isPlayable = 'False'))
                xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
                xbmcplugin.endOfDirectory(handle=int(sys.argv[1]), succeeded=True)
        else:
            if get('play'):
                #if link == urls or params.get('subtitrare'):
                    #if params.get('subtitrare'):
                        #subtitrare = get_sub(unquote(params.get('subtitrare')), unquote(landing), '1')
                #else: subtitrare = get_sub(link, unquote(landing))
                subtitrare = None
                item = xbmcgui.ListItem(get('title'))
                info = get('info')
                if info: 
                    info = eval(unquote(info))
                    item.setInfo(type="Video", infoLabels=info); item.setArt({'thumb': info.get('Poster') or os.path.join(__settings__.getAddonInfo('path'), 'resources', 'media', 'video.png')})
                else: item.setInfo(type="Video", infoLabels={'Title':unquote(get('title'))})
                item.setInfo('video', {'Cast': [str(params)]})
                try:
                    item.setContentLookup(False)
                except: pass
                try:
                    if subtitrare:
                        item.setSubtitles([subtitrare])
                except: pass
                requests.get('%s/resume' % unquote(get('url')))
                #requests.get('%s/priority?index=%s&priority=1' % (unquote(get('url')), get('ind')))
                xbmc.Player().play(unquote(get('play')), item)
            else:
                url = unquote(get('url'))
                data = requests.get('%sls' % url).json()
                for index, f in enumerate(data.get('files')):
                    popup = []
                    name = f.get('name')
                    save_path = f.get('save_path')
                    priority = f.get('priority')
                    downloaded = f.get('download')
                    progress = f.get('progress')
                    size = f.get('size')
                    play = f.get('url')
                    d_stat = ''
                    if priority == 0:
                        status = TextBB('%.1f%%' % (float(progress) * 100))
                        status += TextBB(' [||] ', 'b')
                        d_stat = ' not downloading'
                        img = os.path.join(ROOT, 'resources', 'media', 'stop-icon.png')
                    else:
                        status = TextBB('%.1f%%' % (float(progress) * 100))
                        status += TextBB(' [>] ', 'b')
                        if progress == 1:
                            d_stat = ' downloaded'
                        else:
                            d_stat = ' downloading'
                        img = os.path.join(ROOT, 'resources', 'media', 'upload-icon.png')
                    if priority > 0:
                        popup.append(('Stop Downloading This file', contextMenustring % quote('%spriority?index=%s&priority=%s' % (url, index, '0'))))
                    else:
                        popup.append(('Start Downloading This file', contextMenustring % quote('%spriority?index=%s&priority=%s' % (url, index, '4'))))
                    info = {'Title': name, 'Plot': '%s %s MB%s' % (name, str(size/1024/1024), d_stat), 'Poster': img}
                    listings.append(self.drawItem(title = '%s %s %s MB' % (status, name, str(size/1024/1024)),
                                    action = 'internTorrentBrowser',
                                    link = {'url': url,
                                            'info': info,
                                            'play': play,
                                            'title': name,
                                            'ind': index},
                                    image = img,
                                    isFolder = 'False',
                                    replaceMenu = 'True',
                                    contextMenu = popup,
                                    isPlayable = 'False',
                                    fileSize = size))
                xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
                xbmcplugin.endOfDirectory(handle=int(sys.argv[1]), succeeded=True)
                
    
    def uTorrentBrowser(self, params={}):
        listings = []
        from resources.lib.utorrent.net import Download
        menu, dirs = [], []
        contextMenustring = 'RunPlugin(%s)' % ('%s?action=%s&url=%s') % (sys.argv[0], 'uTorrentBrowser', '%s')
        get = params.get
        try:
            apps = json.loads(urllib.unquote_plus(get("url")))
        except:
            apps = {}
        action = apps.get('action')
        hash = apps.get('hash')
        ind = apps.get('ind')
        tdir = apps.get('tdir')

        #print str(action)+str(hash)+str(ind)+str(tdir)

        DownloadList = Download().list()
        if DownloadList == False:
            showMessage('Error', 'No connection! Check settings!', forced=True)
            return

        if action:
            if action == 'context':
                xbmc.executebuiltin("Action(ContextMenu)")
                return
            if (ind or ind == 0) and action in ('0', '3'):
                Download().setprio_simple(hash, action, ind)
            elif action in ['play','copy']:
                p, dllist, i, folder, filename = DownloadList, Download().listfiles(hash), 0, None, None
                for data in p:
                    if data['id'] == hash:
                        folder = data['dir']
                        break
                if isRemoteTorr():
                    t_dir = __settings__.getSetting("torrent_dir")
                    torrent_replacement = __settings__.getSetting("torrent_replacement")
                    empty = [None, '']
                    if t_dir in empty or torrent_replacement in empty:
                        if xbmcgui.Dialog().yesno(
                                'Remote Torrent-client',
                                'You didn\'t set up replacement path in setting.',
                                'For example /media/dl_torr/ to smb://SERVER/dl_torr/. Setup now?'):
                            if t_dir in empty:
                                torrent_dir()
                            __settings__.openSettings()
                        return
                    folder = folder.replace(t_dir, torrent_replacement)
                if (ind or ind == 0) and action == 'play':
                    for data in dllist:
                        if data[2] == int(ind):
                            filename = data[0]
                            break
                    filename = os.path.join(folder, filename)
                    xbmc.executebuiltin('PlayMedia("' + filename.encode('utf-8') + '")')
                elif tdir and action == 'copy':
                    path = os.path.join(localize_path(folder), localize_path(tdir))
                    dirs, files=xbmcvfs.listdir(path)
                    if len(dirs) > 0:
                        dirs.insert(0, './ (Root folder)')
                        for dd in dirs:
                            dd = file_decode(dd)
                            dds=xbmcvfs.listdir(os.path.join(path,dd))[0]
                            if len(dds)>0:
                                for d in dds:
                                    dirs.append(dd+os.sep+d)
                        ret = xbmcgui.Dialog().select('Choose directory:', dirs)
                        if ret > 0:
                            path=os.path.join(path, dirs[ret])
                            dirs, files=xbmcvfs.listdir(path)
                    for file in files:
                        file = localize_path(file)
                        if not xbmcvfs.exists(os.path.join(path, file)):
                            xbmcvfs.delete(os.path.join(path, file))
                        xbmcvfs.copy(os.path.join(path, file),os.path.join(folder, file))
                        i=i+1
                    showMessage('Torrent-client Browser', 'Copied %d files!' % i, forced=True)
                return
            elif not tdir and action not in ('0', '3'):
                Download().action_simple(action, hash)
            elif action in ('0', '3'):
                dllist = sorted(Download().listfiles(hash), key=lambda x: x[0])
                for name, percent, ind, size in dllist:
                    if tdir:
                        if '/' in name and tdir in name:
                            menu.append((hash, action, str(ind)))
                    else:
                        menu.append((hash, action, str(ind)))
                Download().setprio_simple_multi(menu)
                return
            xbmc.executebuiltin('Container.Refresh')
            return
        
        if not hash:
            for data in DownloadList:
                status = " "
                img=''
                if data['status'] in ('seed_pending', 'stopped'):
                    status = TextBB(' [||] ', 'b')
                elif data['status'] in ('seeding', 'downloading'):
                    status = TextBB(' [>] ', 'b')
                if data['status']   == 'seed_pending':
                    img = os.path.join(ROOT, 'resources', 'media', 'pause-icon.png')
                elif data['status'] == 'stopped':
                    img = os.path.join(ROOT, 'resources', 'media', 'stop-icon.png')
                elif data['status'] == 'seeding':
                    img = os.path.join(ROOT, 'resources', 'media', 'upload-icon.png')
                elif data['status'] == 'downloading':
                    img = os.path.join(ROOT, 'resources', 'media', 'download-icon.png')
                menu.append(
                    {"title": '[' + str(data['progress']) + '%]' + status + data['name'] + ' [' + str(
                        data['ratio']) + ']', "image":img,
                     "argv": {'hash': str(data['id'])}})
        elif not tdir:
            dllist = sorted(Download().listfiles(hash), key=lambda x: x[0])
            for name, percent, ind, size in dllist:
                if '/' not in name:
                    menu.append({"title": '[' + str(percent) + '%]' + '[' + str(size) + '] ' + name, "image": os.path.join(ROOT, 'resources', 'media', 'magnet.png'),
                                 "argv": {'hash': hash, 'ind': str(ind), 'action': 'context'}})
                else:
                    tdir = name.split('/')[0]
                    # tfile=name[len(tdir)+1:]
                    if tdir not in dirs: dirs.append(tdir)
        elif tdir:
            dllist = sorted(Download().listfiles(hash), key=lambda x: x[0])
            for name, percent, ind, size in dllist:
                if '/' in name and tdir in name:
                    menu.append(
                        {"title": '[' + str(percent) + '%]' + '[' + str(size) + '] ' + name[len(tdir) + 1:], "image": os.path.join(ROOT, 'resources', 'media', 'magnet.png'),
                         "argv": {'hash': hash, 'ind': str(ind), 'action': 'context'}})

        for i in dirs:
            app = {'hash': hash, 'tdir': i}
            link = json.dumps(app)
            popup = []
            folder = True
            actions = [('3', 'High Priority Files'), ('copy', 'Copy Files in Root'), ('0', 'Skip All Files')]
            for a, title in actions:
                app['action'] = a
                popup.append((title, contextMenustring % urllib.quote_plus(json.dumps(app))))
            listings.append(self.drawItem(title = unicode(i),
                                    action = 'uTorrentBrowser',
                                    link = link,
                                    image = img,
                                    isFolder = folder,
                                    replaceMenu = 'True',
                                    contextMenu = popup,
                                    isPlayable = 'False'))

        for i in menu:
            app = i['argv']
            link = json.dumps(app)
            img = i['image']
            popup = []
            if not hash:
                actions = [('start', 'Start'), ('stop', 'Stop'),
                           ('remove', 'Remove'),
                           ('3', 'High Priority Files'), ('0', 'Skip All Files'),
                           ('removedata', 'Remove with files')]

                folder = True
            else:
                actions = [('3', 'High Priority'), ('0', 'Skip File'),
                           ('play', 'Play File')]
                folder = False
            for a, title in actions:
                app['action'] = a
                popup.append((title, contextMenustring % urllib.quote_plus(json.dumps(app))))
            try: titlea = unicode(i['title'])
            except: titlea = i['title']
            listings.append(self.drawItem(title = titlea,
                                    action = 'uTorrentBrowser',
                                    link = link,
                                    image = img,
                                    isFolder = folder,
                                    replaceMenu = 'True',
                                    contextMenu = popup,
                                    isPlayable = 'False'))
        xbmcplugin.addDirectoryItems(int(sys.argv[1]), listings, len(listings))
        xbmcplugin.endOfDirectory(handle=int(sys.argv[1]), succeeded=True)
        return
