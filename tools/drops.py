#!/usr/bin/env python3
"""Timings for the drop on the podcast page (podcast.html): which words are being read, and when.

    python3 tools/drops.py                 every episode that has no timings yet, or whose audio has been re-uploaded
    python3 tools/drops.py staghunt ...    just these posts, made again
    python3 tools/drops.py --check         says what is missing or out of date, and makes nothing

Run it once a new episode is in the podcast feed and has its tile in podcast.html. It writes drops/<post>.json:
    {"audio": the file it was made from, "phrases": [[seconds, roughly which word of the post, the words, when each starts]]}
If an episode's audio is re-uploaded, the page sees that the file is a different one and leaves the drop out until
this has been run again. Rewording a post needs nothing: phrases that have gone are skipped.

How: Whisper writes down what is said, that is matched to the words on the page (ad-libs match nothing), and each
phrase starts right after a pause, so its start is measured from the sound. Every phrase is then listened to again
by itself, and dropped if it isn't those words.

Needs ffmpeg, whisper-cli (brew install ffmpeg whisper-cpp) and numpy. The Whisper model (148 MB) is downloaded the
first time; delete it afterwards with --tidy. Audio is fetched straight from the file, so it doesn't count as a play.
"""
import difflib, json, os, re, shutil, subprocess, sys, tempfile, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
try:
    import numpy as np
except ImportError:
    for other in ('python3.13', 'python3.12', 'python3.11', 'python3.10'):
        if shutil.which(other) and not subprocess.run([other, '-c', 'import numpy'], capture_output=True).returncode:
            os.execvp(other, [other] + sys.argv)
    sys.exit('This needs numpy: pip3 install numpy')

SITE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(SITE, 'drops')
FEED = 'https://anchor.fm/s/10423efc4/podcast/rss'
MODEL = os.environ.get('WHISPER_MODEL', os.path.expanduser('~/.cache/whisper-models/ggml-base.en.bin'))
MODEL_URL = 'https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.en.bin'
RATE = 16000


# ---------- words ----------
SPLIT = re.compile(r'[\s\u2014\u2013/-]+')                       # the same rules as wordsOf in podcast.html
plain = lambda w: re.sub(r'[^a-z0-9]', '', w.lower())
split = lambda text: [w for w in map(plain, SPLIT.split(text)) if w]

class Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.out, self.skip = [], 0
    def handle_starttag(self, tag, attrs): self.skip += tag in ('script', 'style', 'noscript')
    def handle_endtag(self, tag): self.skip = max(0, self.skip - (tag in ('script', 'style', 'noscript')))
    def handle_data(self, data): self.skip or self.out.append(data)

def page_words(post):
    html = open(os.path.join(SITE, post + '.html'), encoding='utf-8', errors='ignore').read()
    text = Text()
    text.feed(html[max(0, html.lower().find('<body')):])
    return split(' '.join(text.out))


# ---------- the episodes ----------
def episodes():
    """Each tile in podcast.html with its audio file, matched to the feed the same way as on the page."""
    html = open(os.path.join(SITE, 'podcast.html'), encoding='utf-8').read()
    unescape = __import__('html').unescape
    tiles = [(m[1], unescape(m[2])) for m in re.finditer(r'<a class="episode" id="[^"]*"[^>]*? href="([^"]+)\.html" title="([^"]*)"', html)]
    with urllib.request.urlopen(FEED, timeout=60) as r:
        items = ET.fromstring(r.read()).findall('./channel/item')[::-1]
    letters = lambda s: re.sub(r'[\W_]', '', s.lower())
    names, feed = [letters(t) for _, t in tiles], [letters(i.findtext('title')) for i in items]
    found = []
    for n, (post, title) in enumerate(tiles):
        item = items[feed.index(names[n])] if names[n] in feed else items[n] if n < len(items) and feed[n] not in names else None
        url = item.find('enclosure').get('url') if item is not None else None
        if url and '/podcast/play/' in url:                      # past the play counter, to the file itself
            url = urllib.parse.unquote(url.split('/podcast/play/')[1].split('/', 1)[1])
        found.append((post, title, url))
    return found

audio_name = lambda url: url.split('?')[0].rsplit('/', 1)[1]

def made(post):
    try:
        return json.load(open(os.path.join(OUT, post + '.json')))
    except (OSError, ValueError):
        return None


# ---------- listening ----------
def get_model():
    if not os.path.exists(MODEL):
        if shutil.disk_usage(os.path.expanduser('~')).free < 1e9:
            sys.exit('Less than 1 GB free: the Whisper model and the audio need some room.')
        os.makedirs(os.path.dirname(MODEL), exist_ok=True)
        print('Downloading the Whisper model (148 MB)')
        subprocess.run(['curl', '-fsSL', '-o', MODEL + '.part', MODEL_URL], check=True)
        os.replace(MODEL + '.part', MODEL)

def whisper(y, spans, folder, *options):
    """What is said in each (from, to) of the sound, in seconds: [[(from, to, text)]], with times in the whole sound."""
    files = []
    for n, (a, b) in enumerate(spans):
        files.append(os.path.join(folder, f'{n:04d}.wav'))
        piece = (y[int(a * RATE):int(b * RATE)] * 32767).astype('<i2').tobytes()
        with open(files[-1], 'wb') as f:
            f.write(b'RIFF' + (36 + len(piece)).to_bytes(4, 'little') + b'WAVEfmt ' + (16).to_bytes(4, 'little') + (1).to_bytes(2, 'little')
                    + (1).to_bytes(2, 'little') + RATE.to_bytes(4, 'little') + (RATE * 2).to_bytes(4, 'little') + (2).to_bytes(2, 'little')
                    + (16).to_bytes(2, 'little') + b'data' + len(piece).to_bytes(4, 'little') + piece)
    for i in range(0, len(files), 100):
        subprocess.run(['whisper-cli', '-m', MODEL, '-np', '-mc', '0', '-oj', *options, *files[i:i + 100]], capture_output=True, check=True)
    out = []
    for f, (a, _) in zip(files, spans):
        said = json.load(open(f + '.json', encoding='utf-8', errors='ignore'))['transcription']
        out.append([(a + s['offsets']['from'] / 1000, a + s['offsets']['to'] / 1000, s['text'].strip()) for s in said if s['text'].strip()])
        os.remove(f)
        os.remove(f + '.json')
    return out

def chunks(y, every=25):
    """Pieces of about 25 s, cut where it is quietest. Whisper drifts and merges repeats over anything longer."""
    m = len(y) // 160
    db = 20 * np.log10(np.sqrt((y[:m * 160].reshape(m, 160) ** 2).mean(1)) + 1e-9)
    quiet, cuts, c, step = np.convolve(db, np.ones(30) / 30, 'same'), [0], 0, every * 100
    while c + int(step * 1.2) < m:
        lo, hi = c + int(step * .76), min(m, c + int(step * 1.16))
        c = lo + int(np.argmin(quiet[lo:hi]))
        cuts.append(c)
    cuts.append(m)
    return [(a / 100, b / 100) for a, b in zip(cuts, cuts[1:])]

def find_pauses(y):
    """Every quiet spot of 0.2 s or more, as (how long, when it ends). Quiet is 20 dB under the speech around it."""
    h = RATE // 200
    k = len(y) // h
    db = np.convolve(20 * np.log10(np.sqrt((y[:k * h].reshape(k, h) ** 2).mean(1)) + 1e-9), np.ones(3) / 3, 'same')
    loud = np.array([np.percentile(db[max(0, j - 600):j + 600], 85) for j in range(0, k, 100)]).repeat(100)[:k]
    edge = np.diff(np.r_[0, (db < loud - 20).astype(int), 0])
    return [((b - a) / 200, b / 200) for a, b in zip(np.where(edge > 0)[0], np.where(edge < 0)[0]) if b - a >= 40 and b < k]


# ---------- matching ----------
def after_pauses(said, pauses):
    """Which word follows each pause: the best single path through the episode. A word is a good guess near its rough
    time, after punctuation, and with about as much said since the last pause as there was time for."""
    T = np.array([w[0] for w in said])
    C = np.r_[0, np.cumsum([.10 + .055 * len(w[1]) for w in said])]
    rate = sum(q[1] - q[0] - p[1] for p, q in zip(pauses, pauses[1:])) / C[-1]
    paths, before, ended = [], {0: (0, None)}, pauses[0][1]
    for n, (length, end) in enumerate(pauses):
        here = {}
        for s in np.where(abs(T - end) < 1)[0].tolist():
            stop = said[s][2]
            own = 2 * abs(T[s] - end) - .5 * stop * min(1, length / .4) + (0 if stop else .8)
            best = None
            for r, (cost, _) in before.items():
                if r >= s and n:
                    continue
                need, got = (C[s] - C[r]) * rate, end - length - ended
                total = cost + own + (2.5 * abs(need - got) / max(.5, need) if n else 0)
                if best is None or total < best[0]:
                    best = (total, r)
            if best:
                here[s] = best
        if here:
            paths.append((n, here))
            before, ended = here, end
    word, s = {}, min(paths[-1][1], key=lambda x: paths[-1][1][x][0])
    for n, here in reversed(paths):
        word[n] = s
        s = here[s][1]
    return word, C, rate

def phrases(y, page, folder):
    said, stop = [], 2                                           # (from, word, 2 after a sentence, 1 after a comma)
    for piece in whisper(y, chunks(y), folder, '-ml', '1', '-sow', '--dtw', 'base.en'):
        for a, b, text in piece:
            parts = [w for w in map(plain, SPLIT.split(text)) if w]
            said += [(a + (b - a) * k / len(parts), w, 0 if k else stop) for k, w in enumerate(parts)]
            if parts:
                stop = 2 if re.search(r'[.?!:]["\'\u201d\u2019)]*$', text) else 1 if re.search(r'[,;\u2014\u2013-]$', text) else 0
    pauses = find_pauses(y)
    word, C, rate = after_pauses(said, pauses)
    blocks = difflib.SequenceMatcher(None, [w[1] for w in said], page, autojunk=False).get_matching_blocks()
    where = {b.a + i: b.b + i for b in blocks if b.size >= 6 for i in range(b.size - 3)}
    out = []
    for n, s in sorted(word.items()):
        if s not in where or not said[s][2] or s + 4 >= len(said):
            continue
        start, quiet = pauses[n][1], pauses[n + 1][1] - pauses[n + 1][0] if n + 1 < len(pauses) else 1e9
        starts = (C[s:s + 4] - C[s]) * rate                      # longer words take longer
        if word.get(n + 1, 0) > s:
            starts = (C[s:s + 4] - C[s]) * (quiet - start) / (C[word[n + 1]] - C[s])
        if quiet < start + starts[3] + .05 or starts[3] > 2.4 or np.diff(starts).min() < .08:
            continue                                             # a pause inside the phrase, or too slow or quick to follow
        out.append([round(start, 2), where[s], ' '.join(page[where[s]:where[s] + 4]), [round(float(x), 2) for x in starts]])
    matched = sum(b.size for b in blocks) / len(said)
    return confirm(y, out, folder), len(out), matched

def confirm(y, out, folder):
    """Listens to each phrase by itself. It has to start with the right words."""
    heard = whisper(y, [(max(0, p[0] - .12), p[0] + max(2.2, p[3][3] + .9)) for p in out], folder, '-nt')
    alike = lambda a, b: a == b or difflib.SequenceMatcher(None, a, b).ratio() > .7
    def good(p, said):
        said, want = split(' '.join(t for _, _, t in said)), p[2].split()
        joined = ''.join(said)
        return bool(said) and (joined.startswith(''.join(want[:3])) or alike(said[0], want[0]) and sum(any(alike(h, w) for h in said[:6]) for w in want) >= 3)
    return [p for p, h in zip(out, heard) if good(p, h)]


def make(post, url):
    with tempfile.TemporaryDirectory(prefix='drops-') as folder:
        raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', url, '-ar', str(RATE), '-ac', '1', '-f', 's16le', '-'], capture_output=True, check=True).stdout
        y = np.frombuffer(raw, dtype='<i2').astype(np.float32) / 32768
        kept, tried, matched = phrases(y, page_words(post), folder)
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, post + '.json'), 'w') as f:
        json.dump({'audio': audio_name(url), 'phrases': kept}, f, separators=(',', ':'))
    times = [0] + [p[0] for p in kept] + [len(y) / RATE]
    longest = max(b - a for a, b in zip(times, times[1:]))
    return f'{post}: {len(y) / RATE / 60:.1f} min, {matched:.0%} of what is said is on the page, {len(kept)} phrases ({tried - len(kept)} thrown out), longest wait {longest:.0f} s'


def main():
    asked = [a[:-5] if a.endswith('.html') else a for a in sys.argv[1:] if not a.startswith('-')]
    todo = []
    for post, title, url in episodes():
        old = made(post)
        why = 'no audio in the feed' if not url else 'no timings yet' if not old else 'new audio' if old.get('audio') != audio_name(url) else ''
        if asked and post in asked:
            todo.append((post, url)) if url else print(f'{post}: {why}')
        elif not asked and why:
            print(f'{post}: {why}')
            if url:
                todo.append((post, url))
    for post in set(asked) - {p for p, _ in todo}:
        print(f'{post}: not an episode in podcast.html, or not in the feed yet')
    if '--check' not in sys.argv and todo:
        get_model()
        failed = []
        def one(job):
            try:
                print(make(*job), flush=True)
            except Exception as e:
                failed.append(job[0])
                print(f'{job[0]}: FAILED, {e}', flush=True)
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(one, todo))
        print(f'{len(todo) - len(failed)} made' + (f', {len(failed)} failed: {" ".join(failed)}' if failed else ''))
    elif not todo:
        print('Nothing to do.')
    if '--tidy' in sys.argv and os.path.exists(MODEL):
        os.remove(MODEL)
        print('Whisper model deleted')


if __name__ == '__main__':
    main()
