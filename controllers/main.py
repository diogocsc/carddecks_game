from odoo import http
from odoo.http import request
import logging
import html as html_lib
import re as re_lib
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    from googletrans import Translator
except ImportError:
    Translator = None

_logger = logging.getLogger(__name__)

# Simple in-memory cache for translations (cleared on server restart)
_translation_cache = {}

# (target_url, utm_source_name) -> '/r/<code>' for card links already
# resolved through the Link Tracker (cleared on server restart)
_tracker_cache = {}


class Game(http.Controller):

    def _get_user_language(self):
        """Get current user's language code"""
        # Priority 1: Check URL path for language prefix (e.g., /pt/game)
        path_parts = request.httprequest.path.split('/')
        if len(path_parts) > 1 and len(path_parts[1]) == 2:
            lang_code = path_parts[1]
            _logger.info(f"Language from URL path: {lang_code}")
            return lang_code
        
        # Priority 2: Check frontend_lang cookie (set by Odoo website language selector)
        frontend_lang_cookie = request.httprequest.cookies.get('frontend_lang', None)
        if frontend_lang_cookie:
            lang_code = frontend_lang_cookie.split('_')[0] if '_' in frontend_lang_cookie else frontend_lang_cookie
            _logger.info(f"Language from frontend_lang cookie: {frontend_lang_cookie} -> {lang_code}")
            return lang_code
        
        # Priority 3: Check Odoo context language
        context_lang = request.env.context.get('lang', None)
        if context_lang:
            lang_code = context_lang.split('_')[0] if '_' in context_lang else context_lang
            _logger.info(f"Language from context: {context_lang} -> {lang_code}")
            return lang_code
        
        # Default: English
        _logger.info("No language detected, defaulting to English")
        return 'en'


    def _utm_record(self, model, name):
        record = request.env[model].sudo().search(
            [('name', '=', name)], limit=1)
        return record or request.env[model].sudo().create(
            {'name': name})

    def _tracked_url(self, target, deck=None):
        """Return the Link Tracker short URL for a card link.

        Every link converted in a card gets a corresponding
        link.tracker entry (created on first conversion, reused
        afterwards) and the link presented in the card is the
        tracker one (/r/<code>), so clicks are counted. Links
        that already are tracker links (e.g. the donation and
        Papo shop system links) are left as they are. Any
        failure falls back to the original target: a card must
        never break because tracking failed.
        """
        # Already a tracker link: relationalgames.com/r/<code>
        if re_lib.search(r'(?:^|//|www\.)[\w.-]+/r/[\w-]+', target) \
                or target.startswith('/r/'):
            return target
        source_name = 'deck-%s' % deck.id if deck and deck.id \
            else 'card-link'
        cache_key = (target, source_name)
        if cache_key in _tracker_cache:
            return _tracker_cache[cache_key]
        try:
            if 'link.tracker' not in request.env:
                return target
            campaign = self._utm_record(
                'utm.campaign', 'relational-games-cards')
            medium = self._utm_record('utm.medium', 'card')
            source = self._utm_record('utm.source', source_name)
            domain = [('url', '=', target),
                      ('campaign_id', '=', campaign.id),
                      ('medium_id', '=', medium.id),
                      ('source_id', '=', source.id)]
            Tracker = request.env['link.tracker'].sudo()
            tracker = Tracker.search(domain, limit=1)
            if not tracker:
                title = 'Card link: %s' % target
                if deck and deck.name:
                    title = '%s (%s)' % (title, deck.name)
                try:
                    tracker = Tracker.create({
                        'url': target,
                        # Title given so Odoo does not fetch the
                        # target page to guess one.
                        'title': title[:255],
                        'label': 'card-link',
                        'campaign_id': campaign.id,
                        'medium_id': medium.id,
                        'source_id': source.id,
                    })
                except Exception:
                    # A parallel render may have created it first
                    # (unique url+campaign+medium+source).
                    tracker = Tracker.search(domain, limit=1)
                    if not tracker:
                        raise
            code = tracker.code
            if not code:
                return target
            tracked = '/r/%s' % code
            _tracker_cache[cache_key] = tracked
            return tracked
        except Exception:
            _logger.warning(
                'Link Tracker entry failed for card link %s',
                target, exc_info=True)
            return target

    def _linkify(self, text, deck=None):
        if not text:
            return text
        escaped = html_lib.escape(text)

        def _anchor(match):
            shown = match.group(1)
            # Sentence punctuation glued to a path is not part
            # of the link.
            trailing = ''
            while shown and shown[-1] in '.,;:!?)':
                trailing = shown[-1] + trailing
                shown = shown[:-1]
            target = shown if shown.startswith('http') \
                else 'https://' + shown
            href = self._tracked_url(
                html_lib.unescape(target), deck=deck)
            return '<a href="%s" target="_blank" ' \
                'rel="noopener">%s</a>%s' % (
                    html_lib.escape(href, quote=True), shown, trailing)

        return re_lib.sub(
            r'(?<![\w@])((?:https?://)?(?:www\.)?[\w-]+\.[a-z]{2,}'
            r'(?:/[^\s<]*)?)', _anchor, escaped)

    def _translate_text(self, text, target_lang):
        """Single text translation worker function with caching"""
        if not text or not text.strip():
            return text
        
        # Donation cards already exist in PT and EN; never machine-translate them
        if 'relationalgames.com/donate' in text or '/r/donate-card' in text:
            pt_texts = {'Enjoying the game? 💬 This project lives on donations. If you can, support it at relationalgames.com/r/donate-card — thank you!': 'Estás a gostar do jogo? 💬 Este projeto vive de donativos. Se puderes, apoia em relationalgames.com/r/donate-card — obrigado!', 'A conversation can change a day. ❤️ Help keep these decks free with a donation at relationalgames.com/r/donate-card': 'Uma conversa pode mudar um dia. ❤️ Ajuda a manter estes baralhos gratuitos com um donativo em relationalgames.com/r/donate-card', 'A pause to say thanks 🙏 If this game gave you a good moment, consider a donation at relationalgames.com/r/donate-card': 'Pausa para agradecer 🙏 Se este jogo te trouxe um bom momento, considera um donativo em relationalgames.com/r/donate-card', 'Enjoyed this conversation? 💬 A small donation helps create more decks at relationalgames.com/r/donate-card': 'Gostaste desta conversa? 💬 Um pequeno donativo ajuda a criar mais baralhos em relationalgames.com/r/donate-card', 'This game is free thanks to its supporters. ❤️ Join them at relationalgames.com/r/donate-card': 'Este jogo é gratuito graças a quem apoia. ❤️ Junta-te em relationalgames.com/r/donate-card', 'A pause, a thank you 🙏 Support the project at relationalgames.com/r/donate-card': 'Uma pausa, um obrigado 🙏 Apoia o projeto em relationalgames.com/r/donate-card', 'Conversations that bring people closer deserve to continue. 💬 Donations at relationalgames.com/r/donate-card': 'Conversas que aproximam merecem continuar. 💬 Donativos em relationalgames.com/r/donate-card', 'If this moment was worth it, consider supporting at relationalgames.com/r/donate-card ❤️': 'Se este momento valeu a pena, considera apoiar em relationalgames.com/r/donate-card ❤️', 'Help keep Relational Games free for everyone: relationalgames.com/r/donate-card': 'Ajuda a manter o Relational Games gratuito para todos: relationalgames.com/r/donate-card', 'Small donations, big conversations 💬 relationalgames.com/r/donate-card': 'Pequenos donativos, grandes conversas 💬 relationalgames.com/r/donate-card', 'Thanks for playing! 🙏 Support us at relationalgames.com/r/donate-card': 'Obrigado por jogares! 🙏 Apoia em relationalgames.com/r/donate-card', 'This deck lives on donations. ❤️ Contribute at relationalgames.com/r/donate-card': 'Este baralho vive de donativos. ❤️ Contribui em relationalgames.com/r/donate-card', 'Want more decks like this? Support at relationalgames.com/r/donate-card 💬': 'Queres mais baralhos como este? Apoia em relationalgames.com/r/donate-card 💬', 'Your help keeps the conversations flowing: relationalgames.com/r/donate-card': 'A tua ajuda mantém as conversas a fluir: relationalgames.com/r/donate-card', 'A coffee for the project? ☕ Donations at relationalgames.com/r/donate-card': 'Um café para o projeto? ☕ Donativos em relationalgames.com/r/donate-card'}
            return pt_texts.get(text, text) if target_lang.startswith('pt') else text
        # Check cache first
        cache_key = f"{target_lang}:{text}"
        if cache_key in _translation_cache:
            return _translation_cache[cache_key]
        
        # Translate if not in cache
        try:
            translator = Translator()
            # URLs/domains are never machine-translated: googletrans
            # can drop or mangle e.g. www.diogocordeiro.pt, so swap
            # each one for a placeholder and restore it afterwards.
            urls = []
            def _stash_url(match):
                urls.append(match.group(1))
                return 'URLPLACEHOLDER%d' % (len(urls) - 1)
            protected = re_lib.sub(
                r'((?:https?://)?(?:www\.)?[\w-]+\.[a-z]{2,}(?:/[^\s<]*)?)',
                _stash_url, text)
            protected = protected.replace('Relational Games', 'RELATIONALGAMES').replace('Papo a Papo', 'PAPOAPAPO')
            result = translator.translate(protected, dest=target_lang)
            translated_text = result.text.replace('Relacional Games', 'Relational Games').replace('Papo para Papo', 'Papo a Papo').replace('RELATIONALGAMES', 'Relational Games').replace('PAPOAPAPO', 'Papo a Papo')
            for index, url in enumerate(urls):
                translated_text = translated_text.replace(
                    'URLPLACEHOLDER%d' % index, url)
            
            # Store in cache
            _translation_cache[cache_key] = translated_text
            
            # Limit cache size to 1000 entries to avoid memory issues
            if len(_translation_cache) > 1000:
                # Remove oldest 200 entries
                keys_to_remove = list(_translation_cache.keys())[:200]
                for key in keys_to_remove:
                    del _translation_cache[key]
            
            return translated_text
        except Exception:
            return text

    def _translate_game_content(self, game, target_lang):
        """Translate game content including card text and UI elements - FAST parallel version"""
        try:
            # The /game route is not a website route, so the env
            # language stays the public user's (en_US) whatever
            # language was selected on the site. Translatable
            # fields (deck name, cardText) would then be read in
            # en_US: a card edited in Portuguese, e.g. with a
            # www. link added, played as its older English text
            # without the link. Rebind the game to the selected
            # language so stored texts are read as edited.
            full_lang = {'pt': 'pt_PT', 'en': 'en_US'}.get(
                (target_lang or 'en')[:2], target_lang)
            if game and hasattr(game, 'with_context'):
                game = game.with_context(lang=full_lang)
            # Create a wrapper object that preserves the original game
            class GameWrapper:
                def __init__(self, original_game):
                    self._original_game = original_game
                    # Set default UI button texts (fallback to English)
                    self.next_card_text = "Next Card"
                    self.start_game_text = "Start Game"
                    self.new_game_text = "New Game"
                    
                def __getattr__(self, name):
                    # Delegate to original game for any attribute not explicitly set
                    return getattr(self._original_game, name)
            
            wrapped_game = GameWrapper(game)

            # A deck that only exists in another language (e.g.
            # Papo a Papo, Portuguese only) is shown as-is, with a
            # language notice in the template -- never machine
            # translated into a language it does not exist in.
            # UI buttons still follow the selected language.
            deck_available = True
            is_available = getattr(game.deck, 'is_available_in', None) \
                if game and game.deck else None
            if callable(is_available):
                try:
                    deck_available = bool(is_available(target_lang))
                except Exception:
                    deck_available = True
            
            # Only translate if Translator is available and target language is not English
            if Translator and target_lang != 'en':
                _logger.info(f"Translating game content to {target_lang} (parallel mode)")
                
                # Prepare all translation tasks
                translation_tasks = []
                
                # Task 1: Deck name
                if deck_available and game.deck and game.deck.name:
                    translation_tasks.append(('deck_name', game.deck.name))
                
                # Task 2: Card text
                if deck_available and game.currentCard and game.currentCard.cardText:
                    translation_tasks.append(('card_text', game.currentCard.cardText))
                
                # Task 3-5: UI buttons
                translation_tasks.extend([
                    ('next_card', "Next Card"),
                    ('start_game', "Start Game"),
                    ('new_game', "New Game"),
                ])
                
                # Execute all translations in parallel using ThreadPoolExecutor
                translations = {}
                if translation_tasks:
                    with ThreadPoolExecutor(max_workers=min(5, len(translation_tasks))) as executor:
                        # Submit all translation tasks
                        future_to_task = {
                            executor.submit(self._translate_text, text, target_lang): task_type
                            for task_type, text in translation_tasks
                        }
                        
                        # Collect results as they complete
                        for future in as_completed(future_to_task):
                            task_type = future_to_task[future]
                            try:
                                translations[task_type] = future.result()
                            except Exception as e:
                                _logger.warning(f"Translation failed for {task_type}: {e}")
                                # Keep original text if translation fails
                                translations[task_type] = dict(translation_tasks).get(task_type, '')
                
                # Apply translations using wrappers
                
                # Deck wrapper
                if 'deck_name' in translations and game.deck:
                    class DeckWrapper:
                        def __init__(self, original_deck, translated_name):
                            self._original_deck = original_deck
                            self.name = translated_name
                        
                        def __getattr__(self, name):
                            return getattr(self._original_deck, name)
                    
                    wrapped_game.deck = DeckWrapper(game.deck, translations['deck_name'])
                    _logger.info(f"Deck: {game.deck.name} -> {translations['deck_name']}")
                
                # Card wrapper
                if 'card_text' in translations and game.currentCard:
                    outer = self
                    class CardWrapper:
                        def __init__(self, original_card, translated_text):
                            self._original_card = original_card
                            self.cardText = translated_text
                            self.cardText_html = outer._linkify(translated_text, deck=game.deck if game else None)
                        
                        def __getattr__(self, name):
                            return getattr(self._original_card, name)
                    
                    wrapped_game.currentCard = CardWrapper(game.currentCard, translations['card_text'])
                    _logger.info(f"Card: {len(game.currentCard.cardText)} chars translated")
                
                # Button translations
                wrapped_game.next_card_text = translations.get('next_card', "Next Card")
                wrapped_game.start_game_text = translations.get('start_game', "Start Game")
                wrapped_game.new_game_text = translations.get('new_game', "New Game")
                
                _logger.info(f"Buttons: {wrapped_game.next_card_text}, {wrapped_game.start_game_text}, {wrapped_game.new_game_text}")
            else:
                _logger.info(f"No translation needed: Translator={Translator is not None}, target_lang={target_lang}")
                if game.currentCard:
                    outer = self
                    class CardWrapper:
                        def __init__(self, original_card):
                            self._original_card = original_card
                            self.cardText = original_card.cardText
                            self.cardText_html = outer._linkify(original_card.cardText, deck=game.deck if game else None)
                        def __getattr__(self, name):
                            return getattr(self._original_card, name)
                    wrapped_game.currentCard = CardWrapper(game.currentCard)
            
            if not deck_available and game.currentCard:
                outer = self
                class OriginalCardWrapper:
                    def __init__(self, original_card):
                        self._original_card = original_card
                        self.cardText = original_card.cardText
                        self.cardText_html = outer._linkify(
                            original_card.cardText,
                            deck=game.deck if game else None)
                    def __getattr__(self, name):
                        return getattr(self._original_card, name)
                wrapped_game.currentCard = OriginalCardWrapper(
                    game.currentCard)

            return wrapped_game

        except Exception as e:
            _logger.error(f"Game translation failed: {str(e)}", exc_info=True)
            # Return original game with default button texts
            game.next_card_text = "Next Card"
            game.start_game_text = "Start Game"
            game.new_game_text = "New Game"
            return game

    @http.route("/game", auth="public")
    def game(self, **kwargs):
        Game = http.request.env["carddecks_game.game"]
        game = Game.sudo().search([("base64_name", "=", kwargs.get("id"))])
        if not kwargs.get("start"):
            game.next_card_button()
        
        # Get user's current language for translation
        user_lang = self._get_user_language()
        cookies = request.httprequest.cookies
        _logger.info(f"Game request - Detected language: {user_lang}, Path: {request.httprequest.path}, Context lang: {request.env.context.get('lang')}, Cookies: frontend_lang={cookies.get('frontend_lang', 'NOT SET')}")
        
        # Translate game content if not English and googletrans is available
        translated_game = self._translate_game_content(game, user_lang)
        
        return http.request.render(
            "carddecks_game.game_template",
            {"game": translated_game}
        )

    @http.route("/game/new", type="http", auth="public", website=True)
    def play_game(self, **kwargs):
        deck_id = kwargs.get("deck_id")
        if not deck_id:
            return request.render("web.http_error", {
                "status": 400,
                "status_message": "Deck not specified",
                "message": "A deck_id must be provided to start a game."
            })

        Game = request.env["carddecks_game.game"].sudo()
        game = Game.create({"deck": int(deck_id)})

        return request.redirect('/game?id=%s&start=1' % game.base64_name)

    @http.route("/game/special/new", auth="public")
    def play_game_2(self, **kwargs):
        """
        This was created following a specific prospect request,
        regarding having cards directed to language learning decks.
        """
        deck_name = kwargs.get("deck_name")
        if not deck_name:
            return {'warning': {
                                'title': 'Warning!',
                                'message': 'Deck not specified'}}
        Game = http.request.env["carddecks_game.game"]
        Deck = http.request.env["carddecks.deck"]
        deck_id = Deck.sudo().search([("name", "=", deck_name)], limit=1).id
        print(f"DECK ID :::: {deck_id}")
        game = Game.sudo().create({"deck": deck_id})
        return request.redirect('/game?id=%s&start=1' % game.base64_name)

    @http.route(['/game/translate'], type='json', auth='public', website=True)
    def translate_game(self, lang_code=None, game_id=None, **kwargs):
        """JSON endpoint to translate game content"""
        if not Translator:
            return {'error': 'googletrans library not available'}
        
        user_lang = lang_code or self._get_user_language()
        if user_lang == 'en':
            return {'message': 'No translation needed for English'}
        
        try:
            # Get game by ID or base64_name
            Game = request.env["carddecks_game.game"]
            if game_id:
                game = Game.sudo().browse(game_id)
            else:
                # Try to get from current session or context
                return {'error': 'Game ID required for translation'}
            
            if not game.exists():
                return {'error': 'Game not found'}
            
            # Translate game content
            translated_game = self._translate_game_content(game, user_lang)
            
            return {
                'success': True,
                'target_language': user_lang,
                'game': {
                    'deck_name': translated_game.deck.name if translated_game.deck else '',
                    'card_text': translated_game.currentCard.cardText if translated_game.currentCard else '',
                    'next_card_text': translated_game.next_card_text,
                    'start_game_text': translated_game.start_game_text,
                    'new_game_text': translated_game.new_game_text,
                }
            }
            
        except Exception as e:
            return {'error': f'Translation failed: {str(e)}'}

    # Disabled - now handled by subscription_plans module
    # @http.route("/decks", auth="public")
    # def deck_list(self, **kwargs):
    #     Deck = http.request.env["carddecks.deck"]
    #     decks = Deck.sudo().search([("is_public", "=", True)])
    #     return http.request.render(
    #         "carddecks_game.deck_list_template",
    #         {"decks": decks}
    #     )


