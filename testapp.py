import os
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from flask import Flask, request, jsonify
from flask_cors import CORS
from dotenv import load_dotenv
from google import genai

load_dotenv()

app = Flask(__name__)
CORS(app)  # Enables Cross-Origin requests from the HTML frontend

client = genai.Client()

URL_RE = re.compile(r"^https?://", re.IGNORECASE)


def clean_url(value):
    """Return the value only if it looks like a real http(s) URL, else ''."""
    value = str(value or '').strip()
    return value if URL_RE.match(value) else ''


HEADERS = {
    # Wikimedia asks for a descriptive User-Agent; a browser-like one is safest.
    'User-Agent': 'Mozilla/5.0 (compatible; JourneyMatch/1.0; student project)',
    'Accept': '*/*',
}

# Python's own SSL store is often empty/outdated (e.g. python.org installs on
# macOS), which makes every urllib HTTPS call fail. Reuse certifi's bundle, which
# the Gemini client already depends on, so our lookups work wherever Gemini does.
try:
    import certifi
    import ssl
    SSL_CTX = ssl.create_default_context(cafile=certifi.where())
except Exception:
    SSL_CTX = None


def open_url(url, extra_headers=None, timeout=6):
    req = urllib.request.Request(url, headers=dict(HEADERS, **(extra_headers or {})))
    return urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX)


def fetch_json(url):
    with open_url(url) as resp:
        return json.loads(resp.read().decode('utf-8'))


def image_loads(url):
    """
    True  -> the URL really serves an image.
    False -> the server answered, and it is NOT an image (404, HTML page, ...).
    None  -> we could not check (no network, SSL problem, hot-link protection).
             Caller keeps the URL and lets the browser try it.
    """
    if not url:
        return False
    try:
        with open_url(url, {'Range': 'bytes=0-0'}) as resp:
            return resp.getheader('Content-Type', '').lower().startswith('image/')
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 429):           # blocked for bots; browser may still load it
            print(f"Image check inconclusive ({e.code}) for {url}")
            return None
        print(f"Image check: {e.code} for {url}")
        return False
    except Exception as e:                     # network / SSL / timeout
        print(f"Image check could not run ({e.__class__.__name__}: {e}) for {url}")
        return None


def wikipedia_search_title(query):
    """Find the best Wikipedia article title for a free-text query."""
    try:
        url = ("https://en.wikipedia.org/w/api.php?action=query&list=search&format=json"
               "&srlimit=1&srsearch=" + urllib.parse.quote(query))
        hits = fetch_json(url).get('query', {}).get('search', [])
        return hits[0]['title'] if hits else ''
    except Exception as e:
        print(f"Wikipedia search failed for '{query}': {e}")
        return ''


def wikipedia_lookup(name, country):
    """
    Image + link from Wikipedia's public REST API (no key needed).
    Returns (image_url, page_url); either may be ''.
    """
    candidates = [f"{name}, {country}" if country else name, name]
    found = wikipedia_search_title(f"{name} {country}".strip())
    if found:
        candidates.insert(0, found)

    for title in candidates:
        try:
            url = ("https://en.wikipedia.org/api/rest_v1/page/summary/"
                   + urllib.parse.quote(title.replace(' ', '_')))
            info = fetch_json(url)
            if info.get('type') == 'disambiguation':
                continue
            # Use the thumbnail URL exactly as given: Wikipedia's thumbnail server
            # rejects hand-edited sizes (HTTP 400). Fall back to the original image.
            image = ((info.get('thumbnail') or {}).get('source', '')
                     or (info.get('originalimage') or {}).get('source', ''))
            page = (info.get('content_urls') or {}).get('desktop', {}).get('page', '')
            if image or page:
                return image, page
        except Exception as e:  # network error, 404, bad JSON ...
            print(f"Wikipedia lookup failed for '{title}': {e}")
    return '', ''


def parse_no_match(text):
    """
    Return the model's reason string when it reported that the words cannot be
    matched to real destinations, otherwise ''.
    """
    cleaned = text.strip()

    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", cleaned, re.DOTALL)
    if fence:
        cleaned = fence.group(1)

    if not cleaned.startswith('{'):
        match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if not match:
            return ''
        cleaned = match.group(0)

    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        return ''

    if isinstance(data, dict) and data.get('no_match'):
        return str(data.get('reason') or
                   'Those words did not point to any real destination.')
    return ''


def parse_destinations(text):
    """Pull a list of destination dicts out of the model's reply."""
    cleaned = text.strip()

    # Strip ```json ... ``` fences if the model added them
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", cleaned, re.DOTALL)
    if fence:
        cleaned = fence.group(1)

    # Fall back to the first [...] block found anywhere in the reply
    if not cleaned.startswith('['):
        match = re.search(r"\[.*\]", cleaned, re.DOTALL)
        if match:
            cleaned = match.group(0)

    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        return []

    if not isinstance(data, list):
        return []

    destinations = []
    for item in data:
        if isinstance(item, dict) and item.get('name'):
            destinations.append({
                'name': str(item.get('name', '')),
                'country': str(item.get('country', '')),
                'description': str(item.get('description', '')),
                'why': str(item.get('why', '')),
                'image_url': clean_url(item.get('image_url')),   # picture of the place
                'link': clean_url(item.get('link')),             # page to read more
            })
    return destinations


def fill_missing_media(destinations):
    """
    Make sure every destination has a photo that actually loads, plus a link.
    The model's own image URL is kept only if it really serves an image;
    otherwise Wikipedia's photo for the place is used.
    """
    for d in destinations:
        if image_loads(d['image_url']) is False:   # definitely broken -> drop it
            d['image_url'] = ''
        if d['image_url'] and d['link']:
            continue
        image, page = wikipedia_lookup(d['name'], d['country'])
        if not d['image_url'] and image and image_loads(image) is not False:
            d['image_url'] = image
        d['link'] = d['link'] or page
    return destinations


@app.route('/api/recommend', methods=['POST'])
def get_recommendation():
    try:
        data = request.get_json()

        # Get the 'question' field (3 words) sent from HTML
        three_words = data.get('question', '')

        if not three_words:
            return jsonify({'error': 'No input provided'}), 400

        prompt = f"""
        You are an expert travel assistant. The user described what they are looking for with
        these words: "{three_words}".

        FIRST decide whether real travel destinations can honestly be matched to those words.
        Reply with ONLY this JSON object, and nothing else, if ANY of the following is true:
          - the words are gibberish, random characters or not real words
          - they describe nothing travel-related at all
          - they contradict each other so no real place could satisfy them
          - they are so vague that any destination would fit equally well
          - you would have to invent or guess places to answer
        {{"no_match": true, "reason": "One short sentence, addressed to the user, saying why."}}

        OTHERWISE recommend exactly 3 ideal destinations that genuinely fit the words.
        Reply with ONLY a JSON array, no markdown fences and no commentary, in this shape:
        [
          {{
            "name": "City or place name",
            "country": "Country",
            "description": "Two or three engaging sentences about the destination.",
            "why": "One sentence tying it back to the user's three words.",
            "image_url": "A direct https link to a real, freely usable photo of the place (prefer upload.wikimedia.org). Use an empty string if unsure.",
            "link": "An https link where the user can read more, e.g. the official tourism site or the Wikipedia page."
          }}
        ]
        Only include URLs you are confident exist; never invent them.
        Do not pad the list with loosely related places just to reach 3 - if you cannot find
        3 that genuinely fit, return the no_match object instead.
        """

        # Call Gemini API
        response = client.models.generate_content(
            model="gemini-3.6-flash",
            contents=prompt,
        )

        print("\n=== GEMINI API RESPONSE ===")
        print(response.text)

        # The model may answer {"no_match": true, "reason": "..."} when the words
        # cannot be matched to real places.
        reason = parse_no_match(response.text)
        destinations = [] if reason else fill_missing_media(parse_destinations(response.text))

        # No usable destinations is itself a no-match, whatever the model replied.
        if not reason and not destinations:
            reason = ("We could not match those words to any real destination. "
                      "Try three words that describe the kind of trip you want.")

        if reason:
            print(f"--- NO MATCH: {reason} ---")
            print("===========================\n")
            return jsonify({
                'success': True,
                'no_match': True,
                'reason': reason,
                'question': three_words,
                'destinations': [],
                'recommendation': ''
            })

        print(f"--- parsed {len(destinations)} destination(s) ---")
        for d in destinations:
            print(f"  {d['name']}: image={d['image_url'] or '-'} link={d['link'] or '-'}")
        print("===========================\n")

        return jsonify({
            'success': True,
            'no_match': False,
            'destinations': destinations,      # structured -> carousel slides (with images + links)
            'recommendation': response.text    # raw text fallback
        })

    except Exception as e:
        print(f"An error occurred: {e}")
        return jsonify({'error': str(e)}), 500


# ---------------------------------------------------------------------------
# Travel plan: the options filled in on travelplan.html (stored in the
# jm_travelplan cookie) plus the ranking the user made on result.html (the
# jm_preferences cookie). The finished plan is printed to this terminal.
# ---------------------------------------------------------------------------
PLAN_COOKIE = 'jm_travelplan'
RANK_COOKIE = 'jm_preferences'
WORDS_COOKIE = 'jm_words'


def ranking_lines(ranking):
    """'1. Cassis, France' per line, best first."""
    lines = []
    for position, pick in enumerate(ranking, start=1):
        if not isinstance(pick, dict) or not pick.get('name'):
            continue
        place = str(pick['name'])
        if pick.get('country'):
            place += ', ' + str(pick['country'])
        lines.append(f"{pick.get('rank', position)}. {place}")
    return lines


@app.route('/api/travelplan', methods=['POST'])
def travel_plan():
    try:
        body = request.get_json(silent=True) or {}
        options = body.get('options') or {}
        ranking = body.get('ranking') or []

        # Fall back to the cookies themselves when the page is served by Flask
        if not options:
            try:
                options = json.loads(request.cookies.get(PLAN_COOKIE) or '{}')
            except json.JSONDecodeError:
                options = {}
        if not ranking:
            try:
                ranking = (json.loads(request.cookies.get(RANK_COOKIE) or '{}')
                           .get('picks') or [])
            except json.JSONDecodeError:
                ranking = []

        required = ['date', 'duration_days', 'airline', 'hotel', 'popularity']
        missing = [name for name in required if not options.get(name)]
        if missing:
            return jsonify({'error': 'Missing options: ' + ', '.join(missing)}), 400

        # Optional: the three words from question.html, only when the user
        # pressed "Match my three words" on the travel plan form.
        words = str(options.get('words') or '').strip()
        if not words and options.get('match_words'):
            words = str(request.cookies.get(WORDS_COOKIE) or '').strip()
        theme = ''
        if options.get('match_words') and words:
            theme = (f'\n        The traveller also described the trip they want with these words: "{words}".'
                     '\n        Keep the whole plan true to that theme: the hotel, the daily activities and'
                     '\n        the places visited should all fit those words, and say in one line how it does.')

        ranked = ranking_lines(ranking)
        ranked_text = "\n        ".join(ranked) if ranked else "(the user has not ranked any destinations)"

        print("\n=== TRAVEL PLAN REQUEST ===")
        print("Options from the cookie:")
        for key in ['budget_label', 'budget_max', 'date', 'duration_days',
                    'airline', 'hotel_label', 'hotel', 'popularity']:
            if key in options:
                print(f"  {key}: {options[key]}")
        if options.get('match_words'):
            print(f"  three words to match: {words or '(none stored)'}")
        print("Ranked destinations from the cookie:")
        for line in ranked or ['  (none)']:
            print('  ' + line if ranked else line)

        prompt = f"""
        You are an expert travel planner. Build a concrete trip plan.

        The traveller ranked these destinations, most wanted first:
        {ranked_text}

        Plan the trip for their TOP ranked destination. Mention the next ranked one only
        if the top choice cannot work within these constraints.

        Their requirements:
        - Maximum total budget: {options.get('budget_label') or options.get('budget_max')}
        - Departure date: {options.get('date')}
        - Duration: {options.get('duration_days')} days
        - Preferred airline: {options.get('airline')}
        - Hotel price range: {options.get('hotel_label') or options.get('hotel')}
          ($ = budget, $$ = mid-range, $$$ = luxury; pick a real hotel in that bracket)
        - Preferred popularity of places to visit: {options.get('popularity')}
        {theme}

        Write plain text, no markdown and no JSON, in this order:
        1. One line naming the destination you are planning for.
        2. Flights: the airline used and a realistic cost estimate.
        3. Accommodation: name a real hotel in the requested price bracket, and the cost
           for the whole stay.
        4. A day-by-day outline, one line per day, matching the duration.
        5. An estimated total cost, and whether it fits the budget.
        Keep every number an estimate and say so.
        """

        response = client.models.generate_content(
            model="gemini-3.6-flash",
            contents=prompt,
        )

        plan = (response.text or '').strip()

        # Print the finished plan to the terminal console
        print("\n--- GEMINI TRAVEL PLAN ---")
        print(plan)
        print("===========================\n")

        return jsonify({'success': True, 'plan': plan})

    except Exception as e:
        print(f"An error occurred building the travel plan: {e}")
        return jsonify({'error': str(e)}), 500


if __name__ == '__main__':
    app.run(debug=True, port=5000)
