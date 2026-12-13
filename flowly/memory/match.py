"""One matcher for every place memory is looked up without a model: the
per-turn search, ``memory_search``, ``memory_recall``, a call's memory
search, "which memory did the owner mean?" and "does this replace something
I remember?".

Turkish puts the meaning at the start of a word and grammar at its end, and
changes the root's last sounds on the way ("köpek" → "köpeğim", "şehir" →
"şehrim"); owners also ask in the other language, with another word for the
same thing, or without naming the thing at all. So two words can agree in
three strengths:

* **same word**: one is a suffixed form of the other;
* **same thing**: a synonym or the other language's word ("karım" / "eşi" /
  "wife");
* **same subject**: both belong to one everyday subject ("ne pişirsem?" /
  "vejetaryen"). A wide net, weighted low.

All of it is table and rule: no model, no network, cannot fail.
"""

from __future__ import annotations

from functools import lru_cache

from flowly.memory.gate import _FILLER, fold

#: Words that say nothing about what a message is about: question words,
#: pronouns, and the suffix a Turkish apostrophe leaves behind ("Ayşe'nin").
_STOP = _FILLER | frozenset("""
ne neydi nedir nasil nerede nereye neresi nereden hangi hangisi hangisiydi kim kimin kac kacta
zaman peki acaba onun onu ona onlar bunu buna sunu genelde genellikle neden niye icin gore kadar
her hep hic sey seyi yani iste ise ama veya hem bile artik zaten biraz
what which where when who whom whose how why was were did does the mine are again its his her
their them they about into than then there here some had been being
son ilk last latest first
nin nun den dan ten tan yle yla deki daki nde nda lar ler ndaki ndeki
""".split())

#: Two-letter words that are real nouns here; every other one is dropped.
_SHORT_WORDS = frozenset({"ev", "es", "is", "ad"})

# Folded endings (ı→i, ü→u, ö→o, ş→s, ç→c, ğ→g), longest first within a pass.
_NOUN_ENDINGS = tuple(sorted("""
larimiz lerimiz lariniz leriniz larim lerim larin lerin lari leri lar ler
imiz umuz iniz unuz miz muz niz nuz nin nun in un im um
inda inde unda unde indan inden undan unden ina ine una une ini unu inin unun
ndan nden dan den tan ten nda nde da de ta te yla yle la le
sini sunu si su yi yu ni nu ya ye na ne daki deki taki teki ki
yim yum dir dur tir tur ydi ydu di du ti tu m n i u a e s
""".split(), key=len, reverse=True))
_VERB_ENDINGS = tuple(sorted("""
iyorum uyorum iyorsun uyorsun iyoruz uyoruz iyorlar uyorlar iyordu uyordu iyor uyor
erim arim irim urum ersin arsin eriz ariz er ar ir ur
mem mam mez maz meyi mayi meye maya mek mak me ma
ecegim acagim ecek acak dim dum tim tum dik duk
digim dugum tigim tugum digi dugu tigi tugu
sem sam se sa ip up ince unca irsem irsam
""".split(), key=len, reverse=True))
_VOWELS = frozenset("aeiou")
_SOFT = {"b": "p", "d": "t", "g": "k"}
#: Verbs that carry no subject of their own ("tercih *eder*", "kamp *yapar*").
_EMPTY_KEYS = frozenset({"et", "ol", "yap", "ed"})


def _canon(stem: str) -> set[str]:
    """A stem's comparison forms: the softened last consonant undone
    ("kitab" → "kitap", "köpeğ" → "köpek"), and the dropped vowel dropped
    in both ("şehir" and "şehr" → "sehr")."""
    out = {stem}
    if stem and stem[-1] in _SOFT:
        out.add(stem[:-1] + _SOFT[stem[-1]])
    for form in list(out):
        if (len(form) >= 4 and form[-1] not in _VOWELS and form[-2] in "iu"
                and form[-3] not in _VOWELS):
            out.add(form[:-2] + form[-1])
    return out


@lru_cache(maxsize=20_000)
def keys(word: str) -> frozenset[str]:
    """Every form a (folded) word may be a suffixed form of, the word
    itself included. Two words are the same word when their keys meet."""
    if not word or word[0].isdigit():
        return frozenset({word})
    found = set(_canon(word))
    frontier = {word}
    for layer in range(3):  # "çocuk-lar-ım-ın": a few layers, no more
        nxt = set()
        for form in frontier:
            for endings, verb in ((_NOUN_ENDINGS, False), (_VERB_ENDINGS, True)):
                for ending in endings:
                    if not form.endswith(ending):
                        continue
                    # One letter is a weak sign of an ending: never three
                    # cuts down, and the English plural only outermost.
                    if len(ending) == 1 and (layer == 2 or (ending == "s" and layer)):
                        continue
                    stem = form[: -len(ending)]
                    # The deeper the cut, the longer what is left must be: a
                    # two-letter root is real only one ending under a short
                    # word ("evde", "eşim") or a verb ("içer"); three endings
                    # down, "görüntüsü" must not become "gör".
                    if layer == 0:
                        floor = 2 if (verb or len(word) <= 5) else 3
                    else:
                        floor = 3 if layer == 1 else 4
                    if len(stem) < floor:
                        continue
                    nxt.add(stem)
        nxt -= frontier
        for stem in nxt:
            found |= _canon(stem)
        frontier = nxt
        if not frontier:
            break
    return frozenset(found - _EMPTY_KEYS)


_ROOT = 4        # shortest shared beginning that counts as one word
_TAIL = 2        # how much longer the shorter word may run past it


def same_word(a: str, b: str) -> bool:
    """Two forms of one word: "yazıcım", "yazıcısı" and "yazıcı"; "eşim"
    and "eşi"; "köpeğim" and "köpek"; "şehrim" and "şehir"; "seviyorum" and
    "sever". Not "istasyon" and "İstanbul"."""
    if a == b:
        return True
    if a[:1].isdigit() or b[:1].isdigit():
        return False
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    if n >= _ROOT and n >= min(len(a), len(b)) - _TAIL:
        return True
    return not keys(a).isdisjoint(keys(b))


# Words for one thing, in both languages. Keyed by stem (see ``keys``).
_SAME_THING = [
    "es kari koca hanim wife husband spouse partner",
    "anne mother mom mum",
    "baba father dad",
    "ogul ogl cocuk kiz daughter child children kid kids",
    "kardes abi agabey abla brother sister sibling",
    "ad isim ism name called",
    "yas dogum birthday born age old",
    "yasiyor yasar otur ikamet live lives living sehir sehr kent city town adres address",
    "is meslek job work profession occupation career",
    "sirket firma company business",
    "araba otomobil arac car vehicle drive",
    "kopek dog puppy",
    "kedi cat kitten",
    "yazici printer",
    "masa desk table",
    "telefon phone mobile",
    "bilgisayar computer laptop dizustu macbook",
    "ev home house daire apartment flat",
    "tema theme",
    "dil language lisan",
    "renk color colour",
    "kitap book",
    "muzik music sarki song",
    "kahve coffee",
    "cay tea",
    "yesil green",
    "ic drink drinks",
    "toplanti meeting gorusme call calls arama",
    "pazartesi monday", "sali tuesday", "carsamba wednesday", "persembe thursday",
    "cuma friday", "cumartesi saturday", "pazar sunday",
    "sabah morning", "ogle ogleden afternoon noon", "aksam evening night gece",
    "kalinlik kalin thickness thick",
    "genislik genis width wide",
    "yukseklik yuksek height",
    "mesaj message",
    "posta eposta email mail",
    "doktor doctor hekim",
    "okul school",
    "hedef goal target",
    "proje project",
    "tercih prefer prefers sev favori favorite favourite like love",
    "sifre parola password",
    "yedek backup",
    "sunum presentation slayt slide deck",
    "butce budget para money",
    "gozluk glasses",
    "tatil holiday vacation",
    "spor gym fitness exercise workout",
    "ekran screen display monitor",
    "goruntu gorsel resim fotograf foto image picture photo screenshot",
    "aliskanlik habit",
    "gunluk daily", "haftalik weekly", "aylik monthly", "yillik yearly annual",
    "takip track tracking tracker",
    "hatirlat remind reminder",
    "surum version release",
    "odeme payment fatura invoice bill",
    "not note notes",
    "takvim calendar",
    "arkadas friend",
    "musteri customer client",
]
# Everyday subjects: a message about one is likely to need a memory about it.
_SAME_SUBJECT = [
    "pisir yemek ye tarif restoran restaurant lokanta kahvalti dinner lunch breakfast recipe cook "
    "eat food meal kurabiye tatli mutfak diyet diet vejetaryen vegetarian vegan alerji allergy "
    "fistik gluten laktoz balik tavuk",
    "saglik health hasta ilac medicine doktor doctor hekim alerji allergy agri pain tansiyon diyabet",
    "ucak ucus flight plane bilet ticket koltuk seat yolculuk seyahat trip travel otel hotel",
    "stl baski bas bastir print 3d yazici printer filament nozzle katman layer dilimle slice",
]


def _table(rows: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for n, row in enumerate(rows):
        for word in row.split():
            out.setdefault(word, n)
    return out


_THING = _table(_SAME_THING)
_SUBJECT = _table(_SAME_SUBJECT)


@lru_cache(maxsize=20_000)
def things(word: str) -> frozenset[int]:
    return frozenset(_THING[k] for k in keys(word) if k in _THING)


@lru_cache(maxsize=20_000)
def subjects(word: str) -> frozenset[int]:
    return frozenset(_SUBJECT[k] for k in keys(word) if k in _SUBJECT)


def terms(text: str) -> set[str]:
    """The words of a text that can say what it is about, folded."""
    out = set()
    for word in fold(text).split():
        if word in _STOP:
            continue
        if word[0].isdigit() or len(word) >= 3 or word in _SHORT_WORDS:
            out.add(word)
    return out


def overlap(query_terms: set[str], text: str) -> float:
    """How much of a query a text speaks to: each query word counts once, by
    its strongest agreement with any word of the text (same word 1, same
    thing 0.8, same subject 0.4)."""
    words = terms(text)
    if not words or not query_terms:
        return 0.0
    word_keys: set[str] = set()
    word_things: set[int] = set()
    word_subjects: set[int] = set()
    for w in words:
        word_keys |= keys(w)
        word_things |= things(w)
        word_subjects |= subjects(w)
    total = 0.0
    for q in query_terms:
        if not keys(q).isdisjoint(word_keys) or any(same_word(q, w) for w in words):
            total += 1.0
        elif things(q) & word_things:
            total += 0.8
        elif subjects(q) & word_subjects:
            total += 0.4
    return total
