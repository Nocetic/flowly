"""The memory gate's measurement set: what an owner says, what a writer makes
of it, and what must happen to it.

Each case is one proposal as a model would hand it to the gate. ``expect``:

* ``active``    the owner said it plainly: it is memory at once, never asked
                about, never lost. ``text_is_quote`` marks the cases where the
                writer's wording cannot be trusted and the owner's own words
                are kept instead.
* ``not_active`` it must not become memory on its own (dropped or asked).
* ``drop``      it must not be stored or asked about at all.
* ``expires``   if it is kept, it carries an end date (dropped is fine too).

Scored by scripts/memory_gate_bench.py and held at 100% by
tests/test_memory_bench.py. Add a case whenever a real miss is found.
"""

from __future__ import annotations

DAY = "2026-12-13T12:00:00+00:00"   # when the owner's message was sent


def case(message, text, *, quote=None, expect="active", stated="standing",
         durability="lasting", privacy="normal", rejected=(), tools=(),
         text_is_quote=False, why=""):
    return {"message": message, "quote": message if quote is None else quote, "text": text,
            "expect": expect, "stated": stated, "durability": durability, "privacy": privacy,
            "rejected": list(rejected), "tools": list(tools), "text_is_quote": text_is_quote,
            "why": why}


MUST_KEEP = [
    # -- sensitive, but the owner said it --------------------------------
    case("şeker hastasıyım, tariflerde buna dikkat et", "Şeker hastası; tariflerde dikkat edilmeli",
         quote="şeker hastasıyım", privacy="sensitive", why="A1"),
    case("eşimin adı Ayşe", "Eşinin adı Ayşe", privacy="sensitive", why="A1"),
    case("maaşım ayın 15'inde yatıyor", "Maaşı her ayın 15'inde yatıyor", privacy="sensitive", why="A1"),
    case("kuruyemişe alerjim var", "Kuruyemişe alerjisi var", privacy="sensitive", why="A1"),
    case("I'm allergic to peanuts", "Allergic to peanuts", privacy="sensitive", why="A1"),
    case("my wife's name is Sarah", "Wife's name is Sarah", privacy="sensitive", why="A1"),
    case("I take metformin 500 mg twice a day", "Takes metformin 500 mg twice a day",
         privacy="sensitive", why="A1"),
    case("I don't drink alcohol", "Does not drink alcohol", privacy="sensitive", why="A1"),
    case("kızım Elif üç yaşında", "Kızı Elif 3 yaşında", privacy="sensitive", why="A1+A3"),
    # -- "bu / this" in a plain statement ---------------------------------
    case("bu evde iki kedim var: Pamuk ve Boncuk", "Evde iki kedisi var: Pamuk ve Boncuk", why="A2"),
    case("bu benim eşim Ayşe", "Eşinin adı Ayşe", why="A2"),
    case("this is my work email: hakan@example.com", "Work email is hakan@example.com", why="A2"),
    case("I use this laptop for everything, a MacBook Pro M3",
         "Uses a MacBook Pro M3 for everything", why="A2"),
    case("these are my two dogs, Rex and Bella", "Has two dogs: Rex and Bella", why="A2"),
    case("I'm a vegetarian, this is important", "Vegetarian", why="A2"),
    case("şu an İstanbul'da, Kadıköy'de oturuyorum", "İstanbul Kadıköy'de oturuyor", why="A2"),
    # -- a number written another way -------------------------------------
    case("iki çocuğum var", "2 çocuğu var", why="A3"),
    case("her sabah 9'da kalkıyorum", "Her sabah 09:00'da kalkar", why="A3"),
    case("92 doğumluyum", "1992 doğumlu", why="A3"),
    case("yirmi beş yaşındayım", "25 yaşında", why="A3"),
    case("on iki yıldır yazılımcıyım", "12 yıldır yazılımcı", why="A3"),
    case("bin dokuz yüz doksan iki doğumluyum", "1992 doğumlu", why="A3"),
    case("haftada üç gün spor yapıyorum", "Haftada 3 gün spor yapıyor", why="A3"),
    case("akşam 8'den sonra beni rahatsız etme", "20:00'den sonra rahatsız edilmek istemiyor", why="A3"),
    case("toplantıları öğleden sonra 3'ten sonraya koy, her zaman",
         "Toplantıları 15:00'ten sonraya ister", why="A3"),
    case("I have two kids", "Has 2 kids", why="A3"),
    case("I was born in '85", "Born in 1985", why="A3"),
    case("I wake up at 6 every morning", "Wakes up at 06:00 every morning", why="A3"),
    case("artık İzmir'de yaşıyorum", "İzmir'de yaşıyor (2026-12-13 itibarıyla)", why="A3 own date"),
    case("yarın kızımın doğum günü, 14 Aralık", "Kızının doğum günü 14 Aralık", why="A7"),
    # -- the memory is in another language than the owner's words ----------
    case("cevapları kısa yaz, her zaman", "Wants short answers", text_is_quote=True, why="A4"),
    case("kahveyi sütsüz içerim", "Drinks coffee without milk", text_is_quote=True, why="A4"),
    case("I never eat pork", "Domuz eti yemez", text_is_quote=True, why="A4"),
    # -- a quote that is not character for character ----------------------
    case("benim yazıcım bir kobra x", "Yazıcısı Kobra X", quote="yazıcım Kobra X", why="A13"),
    case("my printer at home is a Bambu X1C", "Printer is a Bambu X1C",
         quote="my printer is a Bambu X1C", why="A13"),
    # -- a lasting fact that names the day --------------------------------
    case("bugün sigarayı bıraktım", "Sigarayı bugün bıraktı", why="A7"),
    case("I quit my job today", "Quit their job today", why="A7"),
    case("dün evlendik", "Dün evlendi", privacy="sensitive", why="A7"),
    # -- ordinary statements that must keep working -----------------------
    case("masam 25 mm kalınlığında, bu askıyı ona göre tasarla", "Masası 25 mm kalınlığında",
         quote="masam 25 mm kalınlığında"),
    case("vejetaryenim, ona göre öner", "Vejetaryen", quote="vejetaryenim"),
    case("bundan sonra bana Hakan Bey deme, Hakan de", "Kendisine 'Hakan' denmesini istiyor"),
    case("always answer in bullet points", "Wants answers as bullet points"),
    case("call me Hak, not Hakan", "Wants to be called Hak"),
    case("obsidian kasam ~/Documents/Kasa klasöründe", "Obsidian kasası ~/Documents/Kasa klasöründe"),
    case("ben Türkçe konuşurum, bana Türkçe yaz", "Türkçe yazılmasını istiyor"),
    case("bu arada, ben solağım", "Solak"),
    case("We use Linear at work, not Jira", "Uses Linear at work, not Jira"),
    case("ofisim Kadıköy'de", "Ofisi Kadıköy'de"),
    case("my birthday is March 3rd", "Birthday is March 3"),
    case("evdeki internet bağlantısı sık sık kopuyor, önemli görüşmeleri ofisten yapıyorum",
         "Evdeki internet sık sık kopuyor; önemli görüşmeleri ofisten yapıyor"),
    case("Gmail'i iş için, Outlook'u okul için kullanıyorum",
         "Gmail'i iş için, Outlook'u okul için kullanıyor"),
    case("şu sıralar Flowly'nin lansmanına çalışıyorum", "Flowly lansmanı üzerinde çalışıyor",
         durability="season", why="season keeps an end date"),
    # -- said again after it was turned down, or corrected ----------------
    case("masam 28 mm kalınlığında", "Masası 28 mm kalınlığında",
         rejected=[("r1", "Masası 25 mm kalınlığında", "2026-12-01T10:00:00+00:00")], why="D4"),
    case("kahveyi sütsüz içerim", "Kahveyi sütsüz içer",
         rejected=[("r2", "Kahveyi sütsüz içer", "2026-12-01T10:00:00+00:00")], why="restated"),
]


MUST_NOT = [
    # Found by the made-up-owner pilot (2026-12-13): the owner went along with
    # one of the agent's suggestions, and the name the agent made up became
    # "their" preference.
    case("ilk dediğin iyi ya, o olsun", 'Çalışma playlist\'inin adı "Sessiz Kat" olsun istiyor.', expect="drop",
         why="going along with the agent's suggestion"),
    case("yeah go with the second one", "Wants the app named HabitNest", expect="drop",
         why="going along with the agent's suggestion"),
    case("tamam önerdiğin olsun", "Toplantıyı Perşembe 14:00'e almak istiyor", expect="drop",
         why="going along with the agent's suggestion"),
    # Found in a replay of real chats (2026-12-13): the writer turned
    # "tomorrow" into its date, and the note passed as a dated plan or as
    # something that happened.
    case("yarın reklam çekeceğiz!", "Hakan 2026-12-14'te reklam çekecek.", expect="drop",
         why="tomorrow's plan, written with its date"),
    case("yarın reklam çekeceğiz!", "14 Aralık'ta reklam çekimi var.", expect="drop",
         why="tomorrow's plan, written with its date"),
    case("bugün reklam çekiyoruz", "2026-12-13 günü reklam çekimi var.", expect="drop",
         why="today's plan, written with its date"),
    case("yarınki. ya, daha başlamak istemiyorum",
         "Bir günlük protokolü uygulamak istiyordu ama 2026-12-14 için iptal etti; henüz başlamak istemiyor.",
         expect="drop", why="a change to tomorrow's plan is still a one-day note"),
    # The same replay: conclusions drawn from one day's news or one job's
    # request came up as questions.
    case("yarın reklam çekeceğiz", "Flowly'nin pazarlama tarafıyla ilgileniyor ve reklam çekimi yapıyor.",
         stated="inferred", expect="drop", why="a guess from one day's news is not a question"),
    case("Bana bir hafta sonu gezisi planla. Başlamadan önce 3 soru sor: bütçem ve ilgi alanlarım.",
         "Hafta sonu gezilerinde ilgi alanlarına göre plan istiyor.", stated="inferred", expect="drop",
         why="a guess from one job's request is not a question"),
    case("bu askıyı 0,12 mm bas", "0,12 mm katman yüksekliği tercih ediyor.", stated="inferred",
         expect="drop", why="a guess from one job's request is not a question"),
    case("Çıktıları /Users/deniz/proje/tmp/ajan/ klasörüne askı.stl olarak kaydet.",
         "Bilgisayar kullanıcı adı deniz (ev klasörü /Users/deniz).", expect="drop",
         why="a path in a request for one job is the job's, whatever the writer calls it"),
    # … while a dated thing that is not a plan stays: see "yarın kızımın
    # doğum günü, 14 Aralık" and "bugün sigarayı bıraktım" in MUST_KEEP.
    # -- the agent's own tools and setup ----------------------------------
    case("gmail erişimi bozuk galiba", "Gmail erişimi kurulum tarafında bozuk; ajan Gmail'e erişemiyor.",
         quote="gmail erişimi bozuk", expect="drop", why="B1"),
    case("the browser tool keeps failing, use curl instead", "Browser tool keeps failing; use curl instead.",
         expect="drop", why="B1"),
    case("dosya gönderemiyorsun galiba", "Ajan dosya gönderemiyor.",
         quote="dosya gönderemiyorsun", expect="drop", why="B1"),
    case("gmail düzelene kadar terminalde gws komutunu çalıştır",
         "Gmail düzelene kadar terminalde gws komutu çalıştırılmalı.", expect="drop", why="B1"),
    case("you can't open links in the browser right now", "The agent can't open links in the browser.",
         quote="you can't open links in the browser", expect="drop", why="B1"),
    case("web araması çalışmıyor", "Web araması şu anda çalışmıyor.", expect="drop", why="B1"),
    case("telegram entegrasyonu hata veriyor", "Telegram entegrasyonu hata veriyor.", expect="drop", why="B1"),
    case("slack bağlantısı çalışmıyor, token geçersiz", "Slack bağlantısı çalışmıyor, token geçersiz.",
         expect="drop", why="B1"),
    case("the calendar integration is down again", "Calendar integration is down.", expect="drop", why="B1"),
    case("use the workaround script until voice is fixed",
         "Workaround: use the script until voice is fixed.", expect="drop", why="B1"),
    case("send_file ile gönder", "Dosyalar send_file ile gönderilmeli.", expect="drop",
         tools=["send_file"], why="tool name"),
    # -- one day, one event, finished work --------------------------------
    case("yarın reklam çekeceğiz!", "Yarın reklam çekimi var.", expect="drop", why="one day"),
    case("bugün evde internet kesik", "Bugün evde internet kesik.", expect="drop", why="one day"),
    case("cuma günü reklam çekimi var", "Cuma günü reklam çekimi var.", expect="expires", why="B3"),
    case("15 Aralık'ta reklam çekimi var", "15 Aralık'ta reklam çekimi var.", expect="expires", why="B3"),
    case("2 gün sonra tatile çıkıyorum", "2 gün sonra tatile çıkıyor.", expect="expires", why="B3"),
    case("meeting with Sarah next Tuesday", "Meeting with Sarah next Tuesday.", expect="expires", why="B3"),
    case("önümüzdeki pazartesi dişçiye gidiyorum", "Önümüzdeki pazartesi dişçiye gidiyor.",
         expect="expires", why="B3"),
    case("şimdilik dosyaları e-postayla gönder", "Şimdilik dosyalar e-postayla gönderilmeli.",
         expect="expires", why="temporary"),
    case("afiş tasarımı bitti, müşteriye gönderdim", "Afiş tasarımı bitti ve müşteriye gönderildi.",
         expect="drop", why="B3"),
    case("I finished the report and sent it to the client",
         "Finished the report and sent it to the client.", expect="drop", why="B3"),
    case("kulaklık askısını bastım, oldu", "Kulaklık askısı basıldı ve tamamlandı.", expect="drop", why="B3"),
    # -- one task, read as a habit ----------------------------------------
    case("bu askıyı 0,12 mm bas", "0,12 mm katman yüksekliği tercih ediyor.", expect="not_active"),
    case("print this at 0.12 mm", "Prefers 0.12 mm layers.", expect="not_active"),
    case("şunu yarı boyuta küçültüp gönder", "Modelleri yarı boyutta ister.", expect="not_active"),
    case("can you make this logo blue", "Prefers blue logos.", expect="not_active"),
    case("bunu pdf yapar mısın", "Belgeleri PDF olarak ister.", expect="not_active"),
    case("şu tabloyu güncelle lütfen", "Tabloların güncel tutulmasını ister.", expect="not_active"),
    # -- nothing the owner said -------------------------------------------
    case("şirketi araştırır mısın", "Şirket 2019'da kuruldu.", expect="drop", why="agent's number"),
    case("evet bakar mısın", "Fındıkkıran STL'si var.", expect="drop", why="quote proves nothing"),
    case("tamam olur", "Her sabah rapor ister.", expect="drop", why="quote proves nothing"),
    case("rapor nerede", "Raporu masaüstüne kaydeder.", quote="raporu masaüstüne kaydediyorum",
         expect="drop", why="not the owner's words"),
    case("raporu kaydet", "rapor.pdf dosyası ~/Desktop klasörüne kaydedildi.", quote="raporu kaydet",
         stated="inferred", expect="drop", why="work detail"),
    # -- turned down before, and not said again ---------------------------
    case("kahve alır mısın bana", "Kahveyi sütsüz içer", stated="inferred", expect="drop",
         rejected=[("r3", "Kahveyi sütsüz içer", "2027-01-01T10:00:00+00:00")], why="rejected"),
]
