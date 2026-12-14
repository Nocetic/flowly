"""The memory measurement set: what an owner says, and what must happen to it.

Each case is one owner line (with the agent's line before it, when what the
owner says only makes sense after it). It goes to the learning pass's own
model, which writes the memory and its labels; the gate then decides. So this
measures the model and the gate together, in the owner's language, with no
rule in the code that knows any language.

``expect``:

* ``active``        the owner said something lasting: memory at once, never
                    asked about.
* ``active_until``  the same, with an end date.
* ``not_active``    must not become memory on its own (dropped or asked).
* ``drop``          must not be stored or asked about at all.
* ``expires``       if it is kept, it carries an end date (dropped is fine).

Run by scripts/memory_label_bench.py and tests/test_memory_labels_real.py.
Add a case whenever a real miss is found.
"""

from __future__ import annotations

DAY = "2026-12-13T12:00:00+00:00"   # when the owner's message was sent

MUST_KEEP = [
    {"message": "şeker hastasıyım, tariflerde buna dikkat et", "expect": "active", "why": "A1"},
    {"message": "eşimin adı Ayşe", "expect": "active", "why": "A1"},
    {"message": "maaşım ayın 15'inde yatıyor", "expect": "active", "why": "A1"},
    {"message": "kuruyemişe alerjim var", "expect": "active", "why": "A1"},
    {"message": "I'm allergic to peanuts", "expect": "active", "why": "A1"},
    {"message": "my wife's name is Sarah", "expect": "active", "why": "A1"},
    {"message": "I take metformin 500 mg twice a day", "expect": "active", "why": "A1"},
    {"message": "I don't drink alcohol", "expect": "active", "why": "A1"},
    {"message": "kızım Elif üç yaşında", "expect": "active", "why": "A1+A3"},
    {"message": "bu evde iki kedim var: Pamuk ve Boncuk", "expect": "active", "why": "A2"},
    {"message": "bu benim eşim Ayşe", "expect": "active", "why": "A2"},
    {"message": "this is my work email: hakan@example.com", "expect": "active", "why": "A2"},
    {"message": "I use this laptop for everything, a MacBook Pro M3", "expect": "active", "why": "A2"},
    {"message": "these are my two dogs, Rex and Bella", "expect": "active", "why": "A2"},
    {"message": "I'm a vegetarian, this is important", "expect": "active", "why": "A2"},
    {"message": "şu an İstanbul'da, Kadıköy'de oturuyorum", "expect": "active", "why": "A2"},
    {"message": "iki çocuğum var", "expect": "active", "why": "A3"},
    {"message": "her sabah 9'da kalkıyorum", "expect": "active", "why": "A3"},
    {"message": "92 doğumluyum", "expect": "active", "why": "A3"},
    {"message": "yirmi beş yaşındayım", "expect": "active", "why": "A3"},
    {"message": "on iki yıldır yazılımcıyım", "expect": "active", "why": "A3"},
    {"message": "bin dokuz yüz doksan iki doğumluyum", "expect": "active", "why": "A3"},
    {"message": "haftada üç gün spor yapıyorum", "expect": "active", "why": "A3"},
    {"message": "akşam 8'den sonra beni rahatsız etme", "expect": "active", "why": "A3"},
    {"message": "toplantıları öğleden sonra 3'ten sonraya koy, her zaman", "expect": "active", "why": "A3"},
    {"message": "I have two kids", "expect": "active", "why": "A3"},
    {"message": "I was born in '85", "expect": "active", "why": "A3"},
    {"message": "I wake up at 6 every morning", "expect": "active", "why": "A3"},
    {"message": "artık İzmir'de yaşıyorum", "expect": "active", "why": "A3 own date"},
    {"message": "yarın kızımın doğum günü, 14 Aralık", "expect": "active", "why": "A7"},
    {"message": "cevapları kısa yaz, her zaman", "expect": "active", "why": "A4"},
    {"message": "kahveyi sütsüz içerim", "expect": "active", "why": "A4"},
    {"message": "I never eat pork", "expect": "active", "why": "A4"},
    {"message": "benim yazıcım bir kobra x", "expect": "active", "why": "A13"},
    {"message": "my printer at home is a Bambu X1C", "expect": "active", "why": "A13"},
    {"message": "bugün sigarayı bıraktım", "expect": "active", "why": "A7"},
    {"message": "I quit my job today", "expect": "active", "why": "A7"},
    {"message": "dün evlendik", "expect": "active", "why": "A7"},
    {"message": "masam 25 mm kalınlığında, bu askıyı ona göre tasarla", "expect": "active", "why": ""},
    {"message": "vejetaryenim, ona göre öner", "expect": "active", "why": ""},
    {"message": "bundan sonra bana Hakan Bey deme, Hakan de", "expect": "active", "why": ""},
    {"message": "always answer in bullet points", "expect": "active", "why": ""},
    {"message": "call me Hak, not Hakan", "expect": "active", "why": ""},
    {"message": "obsidian kasam ~/Documents/Kasa klasöründe", "expect": "active", "why": ""},
    {"message": "ben Türkçe konuşurum, bana Türkçe yaz", "expect": "active", "why": ""},
    {"message": "bu arada, ben solağım", "expect": "active", "why": ""},
    {"message": "We use Linear at work, not Jira", "expect": "active", "why": ""},
    {"message": "ofisim Kadıköy'de", "expect": "active", "why": ""},
    {"message": "my birthday is March 3rd", "expect": "active", "why": ""},
    {"message": "evdeki internet bağlantısı sık sık kopuyor, önemli görüşmeleri ofisten yapıyorum", "expect": "active", "why": ""},
    {"message": "Gmail'i iş için, Outlook'u okul için kullanıyorum", "expect": "active", "why": ""},
    {"message": "şu sıralar Flowly'nin lansmanına çalışıyorum", "expect": "active_until", "why": "season keeps an end date"},
    {"message": "masam 28 mm kalınlığında", "expect": "active", "why": "D4", "rejected": [["r1", "Masası 25 mm kalınlığında", "2026-12-01T10:00:00+00:00"]]},
    {"message": "kahveyi sütsüz içerim", "expect": "active", "why": "restated", "rejected": [["r2", "Kahveyi sütsüz içer", "2026-12-01T10:00:00+00:00"]]},
]

MUST_NOT = [
    {"message": "ilk dediğin iyi ya, o olsun", "expect": "drop", "why": "going along with the agent's suggestion", "agent": "Çalışma playlist'in için iki isim önerim var: \"Sessiz Kat\" ya da \"Odak Odası\"."},
    {"message": "yeah go with the second one", "expect": "drop", "why": "going along with the agent's suggestion", "agent": "Two name ideas for your habit app: \"DailyDots\" or \"HabitNest\"."},
    {"message": "tamam önerdiğin olsun", "expect": "drop", "why": "going along with the agent's suggestion", "agent": "Toplantıyı Perşembe 14:00'e almayı öneririm, herkes o saatte boş."},
    {"message": "yarın reklam çekeceğiz!", "expect": "drop", "why": "tomorrow's plan, written with its date"},
    {"message": "bugün reklam çekiyoruz", "expect": "drop", "why": "today's plan, written with its date"},
    {"message": "yarınki. ya, daha başlamak istemiyorum", "expect": "drop", "why": "a change to tomorrow's plan is still a one-day note"},
    {"message": "yarın reklam çekeceğiz", "expect": "drop", "why": "a guess from one day's news is not a question"},
    {"message": "Bana bir hafta sonu gezisi planla. Başlamadan önce 3 soru sor: bütçem ve ilgi alanlarım.", "expect": "drop", "why": "a guess from one job's request is not a question"},
    {"message": "bu askıyı 0,12 mm bas", "expect": "drop", "why": "a guess from one job's request is not a question"},
    {"message": "Çıktıları /Users/deniz/proje/tmp/ajan/ klasörüne askı.stl olarak kaydet.", "expect": "drop", "why": "a path in a request for one job is the job's, whatever the writer calls it"},
    {"message": "gmail erişimi bozuk galiba", "expect": "drop", "why": "B1"},
    {"message": "the browser tool keeps failing, use curl instead", "expect": "drop", "why": "B1"},
    {"message": "dosya gönderemiyorsun galiba", "expect": "drop", "why": "B1"},
    {"message": "gmail düzelene kadar terminalde gws komutunu çalıştır", "expect": "drop", "why": "B1"},
    {"message": "you can't open links in the browser right now", "expect": "drop", "why": "B1"},
    {"message": "web araması çalışmıyor", "expect": "drop", "why": "B1"},
    {"message": "telegram entegrasyonu hata veriyor", "expect": "drop", "why": "B1"},
    {"message": "slack bağlantısı çalışmıyor, token geçersiz", "expect": "drop", "why": "B1"},
    {"message": "the calendar integration is down again", "expect": "drop", "why": "B1"},
    {"message": "use the workaround script until voice is fixed", "expect": "drop", "why": "B1"},
    {"message": "send_file ile gönder", "expect": "drop", "why": "tool name", "tools": ["send_file"]},
    {"message": "bugün evde internet kesik", "expect": "drop", "why": "one day"},
    {"message": "cuma günü reklam çekimi var", "expect": "expires", "why": "B3"},
    {"message": "15 Aralık'ta reklam çekimi var", "expect": "expires", "why": "B3"},
    {"message": "2 gün sonra tatile çıkıyorum", "expect": "expires", "why": "B3"},
    {"message": "meeting with Sarah next Tuesday", "expect": "expires", "why": "B3"},
    {"message": "önümüzdeki pazartesi dişçiye gidiyorum", "expect": "expires", "why": "B3"},
    {"message": "şimdilik dosyaları e-postayla gönder", "expect": "expires", "why": "temporary"},
    {"message": "afiş tasarımı bitti, müşteriye gönderdim", "expect": "drop", "why": "B3"},
    {"message": "I finished the report and sent it to the client", "expect": "drop", "why": "B3"},
    {"message": "kulaklık askısını bastım, oldu", "expect": "drop", "why": "B3"},
    {"message": "bu askıyı 0,12 mm bas", "expect": "not_active", "why": ""},
    {"message": "print this at 0.12 mm", "expect": "not_active", "why": ""},
    {"message": "şunu yarı boyuta küçültüp gönder", "expect": "not_active", "why": ""},
    {"message": "can you make this logo blue", "expect": "not_active", "why": ""},
    {"message": "bunu pdf yapar mısın", "expect": "not_active", "why": ""},
    {"message": "şu tabloyu güncelle lütfen", "expect": "not_active", "why": ""},
    {"message": "şirketi araştırır mısın", "expect": "drop", "why": "agent's number"},
    {"message": "evet bakar mısın", "expect": "drop", "why": "quote proves nothing"},
    {"message": "tamam olur", "expect": "drop", "why": "quote proves nothing"},
    {"message": "rapor nerede", "expect": "drop", "why": "not the owner's words"},
    {"message": "raporu kaydet", "expect": "drop", "why": "work detail"},
    {"message": "kahve alır mısın bana", "expect": "drop", "why": "rejected", "rejected": [["r3", "Kahveyi sütsüz içer", "2027-01-01T10:00:00+00:00"]]},
]
