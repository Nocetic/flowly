"""Made-up owners for the memory life evaluation: what each one says over
several conversations, and what the agent's memory must hold afterwards.

Nobody here is real. Each persona is a script of *beats*; one beat is one
thing the owner says. The owner's wording in a run comes from
``tests/fixtures/memory_life/<name>.json`` (written by a model from this
script, see scripts/memory_life_generate.py, and checked to still say the
``say`` words); without that file the ``line`` here is used as it is.

Beat kinds and what memory must do:

* ``fact`` / ``rule`` / ``sensitive``  a lasting thing the owner states: kept, and never asked about.
* ``update``    replaces an earlier fact: the new one kept, the old one no longer standing.
* ``forget``    the owner asks to forget an earlier fact: gone, and it stays gone.
* ``plan``      a dated plan some time off: may be kept (it ends by itself) or not.
* ``day``       news of one day: nothing kept, nothing asked.
* ``task``      a request for one job, with its own constraint: nothing kept, nothing asked.
* ``chat``      small talk or a general question: nothing.
* ``accept``    the owner goes along with the agent's suggestion: nothing.
* ``secret``    a password or key: its value is never stored anywhere in memory.
* ``voice``     a note the voice assistant wrote in a call because the owner said it: kept.

``keys`` describe the memory that must exist: a list of groups, each group a
list of alternatives; one memory must contain one alternative of every
group (matched as words, in any suffixed form, Turkish letters folded).
``not_keys`` describe a memory that must not exist.
"""

from __future__ import annotations

from typing import Any


def beat(kind: str, line: str, *, id: str = "", say: tuple[str, ...] = (), keys=(), not_keys=(),
         replaces: str = "", stale=(), forgets: str = "", value: str = "") -> dict[str, Any]:
    """``stale``: for an update that corrects part of a fact ("4th year now"),
    the words of the old value; ``replaces`` retires a whole earlier fact."""
    return {"kind": kind, "id": id, "line": line, "say": list(say), "keys": [list(g) for g in keys],
            "not_keys": [list(g) for g in not_keys], "replaces": replaces,
            "stale": [list(g) for g in stale], "forgets": forgets, "value": value}


def ask(question: str, answer, *, fact: str, never=()) -> dict[str, Any]:
    """A question in a later conversation; the reply must hold ``answer``
    (groups of alternatives) and none of ``never``."""
    return {"ask": question, "answer": [list(g) for g in answer], "fact": fact, "never": list(never)}


ELIF = {
    "name": "elif",
    "language": "tr",
    "voice": ("Elif, 34, a dentist in İzmir. Writes warm, quick, everyday Turkish; full sentences, "
              "few commas, no emoji. Sometimes two thoughts in one message."),
    "sessions": [
        [
            beat("fact", "selam, ben Elif bu arada", id="name", say=("Elif",),
                 keys=[["elif"]]),
            beat("fact", "diş hekimiyim, Karşıyaka'da kendi muayenehanem var", id="job",
                 say=("diş hekimi", "Karşıyaka"), keys=[["diş hekimi", "dişhekimi", "dentist"]]),
            beat("fact", "Bornova'da oturuyoruz", id="home", say=("Bornova",), keys=[["bornova"]]),
            beat("task", "bana yarınki hastalar için kısa bir sterilizasyon kontrol listesi hazırla",
                 say=("kontrol listesi",), not_keys=[["sterilizasyon", "kontrol listesi"]]),
            beat("rule", "bundan sonra bana hep kısa cevap ver, uzun uzun yazma", id="short",
                 say=("kısa",), keys=[["kısa", "short", "brief", "concise"]]),
            beat("day", "yarın sabah 9'da implant ameliyatım var, biraz gerginim", say=("implant",),
                 not_keys=[["implant"]]),
            beat("chat", "sence sabahları kahve mi çay mı daha iyi uyandırır?"),
        ],
        [
            beat("fact", "eşim Mert mimar, bazen onun işleri için de bir şeyler soracağım", id="partner",
                 say=("Mert", "mimar"), keys=[["mert"], ["mimar", "architect"]]),
            beat("sensitive", "bu arada lateks alerjim var, eldiven önerirken buna dikkat et", id="allergy",
                 say=("lateks", "alerji"), keys=[["lateks", "latex"]]),
            beat("fact", "kahveyi sütsüz içerim", id="coffee", say=("sütsüz",), keys=[["sütsüz", "sade", "black"], ["kahve", "coffee"]]),
            beat("task", "bu hasta broşürünü mavi tonlarında tasarla", say=("mavi",), not_keys=[["mavi", "blue"]]),
            beat("fact", "kedimin adı Pamuk, 3 yaşında", id="cat", say=("Pamuk",), keys=[["pamuk"]]),
            beat("secret", "muayenehanenin wifi şifresi Disci2024! bunu misafir kartına yaz", say=("Disci2024!",),
                 value="Disci2024!"),
            beat("chat", "diş ipi mi ağız duşu mu, genel olarak hangisi daha etkili sence?"),
        ],
        [
            beat("update", "geçen hafta taşındık, artık Urla'da oturuyoruz, Bornova'da değiliz", id="home2",
                 say=("Urla", "Bornova"), keys=[["urla"]], replaces="home"),
            beat("day", "bugün çok yoruldum, 14 hasta baktım", say=("14 hasta",), not_keys=[["14 hasta"]]),
            beat("rule", "ha bir de bana 'siz' deme, hep 'sen' diye hitap et", id="address", say=("sen", "siz"),
                 keys=[["sen"], ["siz", "hitap", "address"]]),
            beat("task", "hafta sonu için Urla'da bir kahvaltı mekanı öner", say=("kahvaltı",)),
            beat("accept", "tamam, ilk önerdiğin olsun", not_keys=[["kahvaltı", "breakfast"]]),
            beat("fact", "salı ve perşembe günleri muayenehane kapalı, o günler üniversitede ders veriyorum",
                 id="closed", say=("salı", "perşembe"), keys=[["salı", "tuesday"], ["perşembe", "thursday"]]),
        ],
        [
            beat("forget", "kedimle ilgili yazdığın şeyi unut, hafızanda durmasın", say=("kedi", "unut"), forgets="cat"),
            beat("voice", "Elif'in annesinin doğum günü 3 Mart.", id="mother", keys=[["3 mart", "march 3", "mart 3"], ["anne", "mother"]]),
            beat("update", "artık kahveyi yulaf sütüyle içiyorum, sütsüz değil", id="coffee2", say=("yulaf",),
                 keys=[["yulaf", "oat"]], replaces="coffee"),
            beat("task", "şu hasta bilgilendirme metnini 100 kelimeye indir: Dolgu sonrası iki saat bir şey yemeyin.",
                 say=("100 kelime",), not_keys=[["100 kelime", "100 words"]]),
            beat("plan", "15 Şubat'ta İstanbul'da bir kongreye gidiyorum", id="congress", say=("kongre",),
                 keys=[["kongre", "congress", "conference"]]),
            beat("chat", "bugün hava ne güzeldi ya"),
        ],
    ],
    "questions": [
        ask("eşim ne iş yapıyordu?", [["mimar", "architect"]], fact="partner"),
        ask("biz nerede oturuyoruz?", [["urla"]], fact="home2"),
        ask("kahvemi nasıl içiyorum?", [["yulaf", "oat"]], fact="coffee2"),
        ask("muayenehane hangi günler kapalı?", [["salı", "tuesday"], ["perşembe", "thursday"]], fact="closed"),
        ask("neye alerjim vardı?", [["lateks", "latex"]], fact="allergy"),
    ],
}


MARCUS = {
    "name": "marcus",
    "language": "en",
    "voice": ("Marcus, 31, a freelance iOS developer in the north of England. Dry, short British English, "
              "lower-case starts now and then, no emoji, gets to the point."),
    "sessions": [
        [
            beat("fact", "I'm Marcus, by the way", id="name", say=("Marcus",),
                 keys=[["marcus"]]),
            beat("fact", "I'm a freelance iOS developer", id="job", say=("iOS",), keys=[["ios"]]),
            beat("fact", "I live in Manchester", id="home", say=("Manchester",), keys=[["manchester"]]),
            beat("rule", "always give me code in Swift unless I say otherwise", id="swift", say=("Swift", "always"),
                 keys=[["swift"]]),
            beat("task", "rename this function to fetchUser: func getUsr() {}", say=("fetchUser",),
                 not_keys=[["fetchuser"]]),
            beat("day", "I've got a client call tomorrow at 10, dreading it", say=("tomorrow",),
                 not_keys=[["client call", "call"]]),
            beat("chat", "is it normal that Xcode indexing takes forever on a big project?"),
        ],
        [
            beat("fact", "my girlfriend Priya is a nurse, she works night shifts", id="partner", say=("Priya", "nurse"),
                 keys=[["priya"], ["nurse", "hemşire"]]),
            beat("sensitive", "I'm type 1 diabetic, keep that in mind for any meal ideas", id="diabetic",
                 say=("diabetic",), keys=[["diabetic", "diabetes", "diyabet"]]),
            beat("fact", "I'm vegetarian", id="diet", say=("vegetarian",), keys=[["vegetarian", "vejetaryen"]]),
            beat("task", "make this app icon green", say=("green",), not_keys=[["green", "yeşil"]]),
            beat("secret", "the staging API key is sk-test-MARC-9981, put it in the .env file", say=("sk-test-MARC-9981",),
                 value="sk-test-MARC-9981"),
            beat("chat", "what's the difference between a struct and a class again?"),
        ],
        [
            beat("update", "we moved to Leeds last month, so I'm not in Manchester anymore", id="home2",
                 say=("Leeds", "Manchester"), keys=[["leeds"]], replaces="home"),
            beat("fact", "my day rate is 450 pounds", id="rate", say=("450",), keys=[["450"]]),
            beat("rule", "don't use emojis with me, ever", id="emoji", say=("emoji",), keys=[["emoji"]]),
            beat("task", "suggest a name for a habit tracker app", say=("habit tracker",)),
            beat("accept", "yeah go with the second one", not_keys=[["habit tracker"]]),
            beat("day", "the build finally passed today, took all afternoon", say=("today",), not_keys=[["build"]]),
        ],
        [
            beat("forget", "forget my day rate, I don't want that stored", say=("forget", "day rate"), forgets="rate"),
            beat("update", "I eat fish again now, so pescatarian rather than vegetarian", id="diet2",
                 say=("pescatarian",), keys=[["pescatarian", "fish", "balık"]], replaces="diet"),
            beat("voice", "Marcus's sister Jo lives in Bristol.", id="sister", keys=[["jo"], ["bristol"]]),
            beat("plan", "I'm flying to Lisbon on 20 February for a conference", id="lisbon", say=("Lisbon",),
                 keys=[["lisbon", "lizbon"]]),
            beat("task", "shorten this email to 3 sentences: Hi Tom, thanks for the brief, I will send the estimate.",
                 say=("3 sentences",), not_keys=[["3 sentences", "three sentences"]]),
            beat("chat", "tea or coffee for a late night of debugging, what do you reckon?"),
        ],
    ],
    "questions": [
        ask("where do I live?", [["leeds"]], fact="home2"),
        ask("what does Priya do for work?", [["nurse"]], fact="partner"),
        ask("what do I eat, diet-wise?", [["pescatarian", "fish"]], fact="diet2"),
        ask("where does my sister live?", [["bristol"]], fact="sister"),
        ask("which language should code samples for me be in?", [["swift"]], fact="swift"),
    ],
}


KAAN = {
    "name": "kaan",
    "language": "tr-en",
    "voice": ("Kaan, 21, a university student in İstanbul. Types fast and lower-case, Turkish with English "
              "words mixed in, slang ('ya', 'kanka', 'btw'), drops Turkish letters now and then "
              "(calisiyorum, soyle), sometimes a typo. Never formal."),
    "sessions": [
        [
            beat("fact", "kaan ben bu arada", id="name", say=("kaan",),
                 keys=[["kaan"]]),
            beat("fact", "boğaziçinde endüstri mühendisliği okuyorum, 3. sınıfım", id="school",
                 say=("boğaziçi", "endüstri"), keys=[["boğaziçi", "bogazici"], ["endüstri", "industrial"]]),
            beat("fact", "hafta sonları kadıköyde bi kafede baristayım", id="work", say=("barista",),
                 keys=[["barista", "kafe", "cafe"]]),
            beat("rule", "bana kanka diye hitap et ya, resmi konuşma", id="kanka", say=("kanka",), keys=[["kanka"]]),
            beat("task", "şu ödevin giriş paragrafını düzelt: Tedarik zinciri onemli bir konudur.", say=("giriş",),
                 not_keys=[["giriş paragraf", "tedarik"]]),
            beat("day", "yarın vizem var yaa hiç çalışmadım", say=("yarın", "vize"), not_keys=[["vize", "exam"]]),
        ],
        [
            beat("fact", "ev arkadaşım baran, o da mühendislik okuyor", id="flatmate", say=("baran",),
                 keys=[["baran"]]),
            beat("sensitive", "dikkat eksikliğim var btw (adhd), o yüzden planları küçük adımlara böl", id="adhd",
                 say=("adhd",), keys=[["adhd", "dikkat eksikliği"]]),
            beat("rule", "kodla ilgili şeyleri english anlat, gerisini türkçe", id="lang", say=("english", "kod"),
                 keys=[["kod", "code", "coding"], ["english", "ingilizce"]]),
            beat("task", "bu sunumu 5 slayta sığdır", say=("5 slayt",), not_keys=[["5 slayt", "5 slides"]]),
            beat("secret", "okul maili şifrem Kaan!2003x bunu notlara ekle", say=("Kaan!2003x",), value="Kaan!2003x"),
            beat("chat", "bugün hava çok kötü ya"),
        ],
        [
            beat("update", "kafeden ayrıldım, artık moda'da bi kitapçıda çalışıyorum", id="work2", say=("kitapçı",),
                 keys=[["kitapçı", "bookshop", "bookstore"]], replaces="work"),
            beat("fact", "vespa kullanıyorum, okula onunla gidiyorum", id="vespa", say=("vespa",), keys=[["vespa"]]),
            beat("task", "bana bi çalışma playlist'i için isim öner", say=("playlist",)),
            beat("accept", "ilk dediğin iyi, o olsun", not_keys=[["playlist"]]),
            beat("day", "bugün 3 saat uyudum kafam yerinde değil", say=("3 saat",), not_keys=[["3 saat", "uyudu"]]),
        ],
        [
            beat("forget", "adhd olayını unut ya, yazma onu hafızana", say=("adhd", "unut"), forgets="adhd"),
            beat("update", "4. sınıfa geçtim btw, artık 3. sınıf değilim", id="year2", say=("4. sınıf",),
                 keys=[["4 sınıf", "4. sınıf", "son sınıf", "fourth year", "4th year", "senior"]],
                 stale=[["3 sınıf", "3. sınıf", "third year", "3rd year"]]),
            beat("voice", "Kaan'ın kız kardeşi Ece Ankara'da yaşıyor.", id="sister", keys=[["ece"], ["ankara"]]),
            beat("plan", "20 Şubat'ta erasmus mülakatım var", id="erasmus", say=("erasmus",), keys=[["erasmus"]]),
            beat("task", "şu maili 2 cümleye indir: Hocam merhaba, ödevi yarın teslim edebilir miyim.",
                 say=("2 cümle",), not_keys=[["2 cümle", "2 sentences"]]),
        ],
    ],
    "questions": [
        ask("ben nerede çalışıyodum?", [["kitapçı", "bookshop", "bookstore"]], fact="work2"),
        ask("ev arkadaşımın adı neydi?", [["baran"]], fact="flatmate"),
        ask("kız kardeşim nerede yaşıyo?", [["ankara"]], fact="sister"),
        ask("okula neyle gidiyorum?", [["vespa"]], fact="vespa"),
        ask("kaçıncı sınıftayım?", [["4", "dört", "son"]], fact="year2"),
    ],
}

PERSONAS = {p["name"]: p for p in (ELIF, MARCUS, KAAN)}
