import json

import pytest

import cli
from scraper import DEFAULT_MAX_TOKENS, Scraper, estimate_tokens, paginate

# Textos con su número de tokens de referencia: el máximo entre cl100k y o200k (tiktoken),
# calculado al calibrar el estimador (prosa, Markdown, código, varias escrituras, emojis,
# base64 y JWT). Se espera que la estimación quede cerca y, si se equivoca, que sea por exceso.
GOLDEN = [
    ('es', 'La Ciudad de México es la capital y ciudad más poblada de México. Fue fundada en 1325 por los mexicas con el nombre de México-Tenochtitlan, sobre un islote del lago de Texcoco.', 50),
    ('en', "Python's asyncio module provides infrastructure for writing single-threaded concurrent code using coroutines, multiplexing I/O access over sockets and other resources.", 29),
    ('ja', '東京都は、日本の首都であり、関東地方に位置する都である。都庁所在地は新宿区。人口は約1400万人で、日本の都道府県の中で最も多い。', 66),
    ('ru', 'Москва — столица России, город федерального значения, административный центр Центрального федерального округа и центр Московской области.', 62),
    ('md', '## Métodos\n\n| Método | Descripción |\n|---|---|\n| [`Array.prototype.map()`](https://developer.mozilla.org/es/docs/Web/JavaScript/Reference/Global_Objects/Array/map) | Crea un nuevo array |\n| **push()** | Añade elementos al final |\n', 63),
    ('code', 'def fetch(self, url: str, timeout: float = 20.0) -> dict:\n    for attempt in range(3):\n        try:\n            resp = self._client.get(url, timeout=timeout)\n            resp.raise_for_status()\n            return resp.json()\n        except httpx.HTTPError as e:\n            last = e\n    raise RuntimeError(f"fallo tras 3 intentos: {last}")\n', 86),
    ('es_quijote', 'r allí andaban. Respondióle Sancho que bajase, que de\n\ntodo le darían buena cuenta. Bajó el cabrero, y, en llegando adonde don\n\nQuijote estaba, dijo:\n\n\n\n— Apostaré que está mirando la mula de alquiler que está muerta en esa\n\nhondonada. Pues a buena fe que ha ya seis meses que está en ese lugar.\n\nDíganme: ¿han topado por ahí a su dueño?\n\n\n\n— No hemos topado a nadie —respondió don Quijote—, sino a un cojín y a una\n\nmaletilla que no lejos deste lugar hallamos.\n\n\n\n— También la hallé yo —respondió el cabrero—, mas nunca la quise alzar ni\n\nllegar a ella, temeroso de algún desmán y de que no me la pidiesen por de\n\nhurto; que es el diablo sotil, y debajo de los pies se levanta allombre\n\ncosa donde tropiece y caya, sin saber cómo ni cómo no.\n\n\n\n— Eso mesmo es lo que yo digo —respondió Sancho—: que también la hallé yo, y\n\nno quise llegar a ella con un tiro de piedra; allí la dejé y allí se queda\n\ncomo se estaba, que no quiero perro con cencerro.\n\n\n\n— Decidme, buen hombre —dijo don Quijote—, ¿sabéis vos quién sea el dueño\n\ndestas prendas?\n\n\n\n— Lo que sabré yo decir —dijo el cabrero— es que «habrá al pie de seis\n\nmeses, poco más a menos, que llegó a una majada de pastores, que estará\n\ncomo tres', 384),
    ('it_prosa', "nche\n\nnoi qui, siam buoni a qualche cosa.--\n\n\n\nLa signora, che, alla presenza d'un provetto cappuccino, aveva studiati\n\ngli atti e le parole, rimasta poi sola con una giovine contadina\n\ninesperta, non pensava più tanto a contenersi; e i suoi discorsi\n\ndivennero a poco a poco così strani, che, in vece di riferirli, noi\n\ncrediam più opportuno di raccontar brevemente la storia antecedente\n\ndi questa infelice; quel tanto cioè che basti a render ragione\n\ndell'insolito e del misterioso che abbiam veduto in lei, e a far\n\ncomprendere i motivi della sua condotta, in quello che avvenne dopo.\n\n\n\nEra essa l'ultima figlia del principe ***, gran gentiluomo milanese,\n\nche poteva contarsi tra i più doviziosi della città. Ma l'alta opinione\n\nche aveva del suo titolo gli faceva parer le sue sostanze appena\n\nsufficienti, anzi scarse, a sostenerne il decoro; e tutto il suo\n\npensiero era di conservarle, almeno quali erano, unite in perpetuo,\n\nper quanto dipendeva da lui. Quanti figliuoli avesse, la storia non\n\nlo dice espressamente; fa solamente intendere che aveva destinati al\n\nchiostro tutti i cadetti dell'uno e dell'altro sesso, per lasciare\n\nintatta la sostanza al primogenito, destinato a conservar", 364),
    ('hy', 'ր և պարսիկներ։ [Հարավային Կովկասում](https://hy.wikipedia.org/wiki/Հարավային_Կովկաս) հայերի ընդհանուր թիվը հասնում է 300.000-ի։ Երկար դարեր անց, հայերը վերջապես կարողանում են հանգիստ շունչ քաշել և սեփական տարածքում ձեռնամուխ լինել ստեղծարար աշխատանքի։\n\n### Երևանի նահանգ\n\n\\[\n[խմբագրել](https://hy.wikipedia.org/w/index.php?title=%D4%B5%D6%80%D6%87%D5%A1%D5%B6&veaction=edit&section=12)|\n\n[խմբագրել կոդը](https://hy.wikipedia.org/w/index.php?title=%D4%B5%D6%80%D6%87%D5%A1%D5%B6&action=edit&section=12)\\]\n\n[Երևանի նահանգը](https://hy.wikipedia.org/wiki/Երևանի_նահանգ) ([1828](https://hy.wikipedia.org/wiki/1828)[–1840](https://hy.wikipedia.org/wiki/1840)), վարչական միավոր էր [Ռուսական կայսրության](https://hy.wikipedia.org/wiki/Ռուսական_կայսրություն) կազմում<sup>[\\[33\\]](https://hy.wikipedia.org/wiki/%D4%B5%D6%80%D6%87%D5%A1%D5%B6#cite_note-ա-33)</sup>։ Նրա տարածքը կազմել է շուրջ 28,000 կմ²<sup>[\\[32\\]](https://hy.wikipedia.org/wiki/%D4%B5%D6%80%D6%87%D5%A1%D5%B6#cite_note-a-32)</sup>՝ զբաղեցնելով [Մեծ Հայքի](https://hy.wikipedia.org/wiki/Մեծ_Հայք) [Այրարատ](https://hy.wikipedia.org/wiki/Այրարատ) նահանգի արևմտյան շրջանները՝ [Արարատյան դաշտը](https://hy.wikipedia.org/wiki/Արարատյան_դաշտ), [Արարատ](https://hy.wikipedia.org/wiki/Արարատ)', 1201),
    ('ka', ' ხელისუფლებამ სისხლით ჩაახშო.\n\n### სსრკ დაშლის შემდეგ\n\nსაბჭოთა კავშირის დაშლის შემდეგ თბილისმა მნიშვნელოვანი არასტაბილურობისა და მღელვარების პერიოდი გადაიტანა. 1991 წლის დეკემბერსა და [1992](https://ka.wikipedia.org/wiki/1992) წლის იანვრის მოკლე სამოქალაქო ომის პერიოდში ქალაქის ცენტრის მნიშვნელოვანი ნაწილი დაინგრა და დაზიანდა. რამდენიმე წელი ქალაქი სხვადასხვა მაფიოზური კლანებისა და არალეგალური მეწარმეების კონფრონტაციის ადგილი იყო. [ედუარდ შევარდნაძის](https://ka.wikipedia.org/wiki/ედუარდ_შევარდნაძე) მმართველობის პერიოდში ([1993](https://ka.wikipedia.org/wiki/1993)[—2003](https://ka.wikipedia.org/wiki/2003)) [კრიმინალმა](https://ka.wikipedia.org/wiki/კრიმინალი?action=edit&redlink=1) და [კორუფციამ](https://ka.wikipedia.org/wiki/კორუფცია) საზოგადოების თითქმის ყველა ფენა და საქმიანობის სფერო მოიცვა. [უმუშევრობის](https://ka.wikipedia.org/wiki/უმუშევრობა) მკვეთრი ზრდის გამო ქალაქის მოსახლეობის დიდი ნაწილი უკიდურესი სიღარიბის ზღვარზე აღმოჩნდა. ცხოვრება იმდენად გაუსაძლისი გახდა, რომ [2003](https://ka.wikipedia.org/wiki/2003) წლის ნოემბერში მოსახლეობის დიდი ნაწილი პროტესტის ნიშნად ქუჩებში გამოვიდა. მღელვარების ტალღამ, რომელიც დღეს [ვარდების რევოლუციის](https://ka.wikipedia.org/wiki/ვარდების_რევოლუცია)', 1679),
    ('th', '565](https://th.wikipedia.org/wiki/การเลือกตั้งผู้ว่าราชการกรุงเทพมหานคร_พ.ศ._2565) และได้รับเลือกตั้งต่อเนื่องอีกสมัยใน[การเลือกตั้ง พ.ศ. 2569](https://th.wikipedia.org/wiki/การเลือกตั้งผู้ว่าราชการกรุงเทพมหานคร_พ.ศ._2569) ด้วยคะแนนเสียงมากกว่า 1.5 ล้านคะแนน\n\nสำหรับการเลือกตั้ง[สมาชิกสภากรุงเทพมหานคร](https://th.wikipedia.org/wiki/สภากรุงเทพมหานคร) (ส.ก.) มักดำเนินไปควบคู่กับกระแสการเมืองระดับชาติและทำหน้าที่เป็นกลไกตรวจสอบฝ่ายบริหาร ใน[การเลือกตั้ง พ.ศ. 2565](https://th.wikipedia.org/wiki/การเลือกตั้งสมาชิกสภากรุงเทพมหานคร_พ.ศ._2565) [พรรคเพื่อไทย](https://th.wikipedia.org/wiki/พรรคเพื่อไทย)และ[พรรคก้าวไกล](https://th.wikipedia.org/wiki/พรรคก้าวไกล)ได้รับเลือกตั้งรวมกันเป็นเสียงข้างมากในสภา ต่อมาใน[การเลือกตั้ง พ.ศ. 2569](https://th.wikipedia.org/wiki/การเลือกตั้งสมาชิกสภากรุงเทพมหานคร_พ.ศ._2569) [พรรคประชาชน](https://th.wikipedia.org/wiki/<https:/th.wikipedia.org/wiki/พรรคประชาชน_(พ.ศ._2567)>)กลายเป็นพรรคที่ได้รับที่นั่งมากที่สุดในสภา (22 ที่นั่ง) ตามด้วย[กลุ่มคนทำงาน](https://th.wikipedia.org/wiki/กลุ่มคนทำงาน) [พรรคประชาธิปัตย์](https://th.wikipedia.org/wiki/พรรคประชาธิปัตย์) และกลุ่มผู้สมัครอื่น ๆ สะท้อนให้เห็นถึงการแข่งขันเชิงพื้นที่และการกระจายตัวของกลุ่มการเมืองท้องถิ่นในแต่ละเขต\n\nเนื่องจากเป็นที่ตั้งของสถาบันหลักทางการเมือง', 888),
    ('hi', '0#cite_note-DTC-57)</sup> हाल ही में [बी आर टी](https://hi.wikipedia.org/wiki/बस_त्वरित_पारगमन) कॉरिडोर की सेवा [अंबेडकर नगर](https://hi.wikipedia.org/wiki/अंबेडकर_नगर) और [दिल्ली गेट](https://hi.wikipedia.org/wiki/दिल्ली_गेट) के बीच आरम्भ हुई है। जिसे तकनीकी खामियों के कारण तोड़ दिया है और अब सड़क को पुराने स्वरूप में बदल दिया गया है। [ऑटो रिक्शा](https://hi.wikipedia.org/wiki/ऑटो_रिक्शा) दिल्ली में यातायात का एक प्रभावी माध्यम है। ये ईंधन के रूप में [सी एन जी](https://hi.wikipedia.org/wiki/कंप्रेस्ड_नैचुरल_गैस) का प्रयोग करते हैं, व इनका रंग हरा होता है। दिल्ली में वातानुकूलित टैक्सी सेवा भी उपलब्ध है जिनका किराया ७.५० से १५ रु/कि॰मी॰ तक है। दिल्ली की कुल वाहन संख्या का ३०% निजी वाहन हैं।<sup>[\\[56\\]](https://hi.wikipedia.org/wiki/%E0%A4%A6%E0%A4%BF%E0%A4%B2%E0%A5%8D%E0%A4%B2%E0%A5%80#cite_note-ecosurv12-56)</sup> दिल्ली में १९२२.३२\xa0कि॰मी॰ की लंबाई प्रति १००\xa0कि॰मी॰२, के साथ भारत का सर्वाधिक सड़क घनत्व मिलता है।<sup>[\\[56\\]](https://hi.wikipedia.org/wiki/%E0%A4%A6%E0%A4%BF%E0%A4%B2%E0%A5%8D%E0%A4%B2%E0%A5%80#cite_note-ecosurv12-56)</sup> दिल्ली भारत के पांच प्रमुख महानगरों से राष्ट्रीय राजमार्गों द्वारा जुड़ा है। ये राजमार्ग हैं: [राष्ट्रीय राजमार्ग](https://hi.wikipedia.org/wiki/भारत_में_राष्ट्रीय_राजमार्गों_की_सूची)', 981),
    ('emoji', 'post gracias wow qué buen love de buen ✨😀🥳\nme qué buen gracias gracias buen me buen de gracias qué ❤️\nqué acuerdo acuerdo gracias qué me qué de love post encanta gracias 🙏🎉\nencanta de love wow post buen acuerdo acuerdo wow me jaja buen ✨\nacuerdo me totalmente 👏🏻👨\u200d👩\u200d👧😂✨\njaja encanta me great post increíble great me buen acuerdo 🙏😂🥳\nincreíble totalmente encanta acuerdo buen buen de gracias 👏🏻👨\u200d👩\u200d👧\nthis totalmente gracias qué wow 👏🏻\nacuerdo great this love jaja jaja increíble jaja acuerdo totalmente acuerdo 🎉💯🎉🇲🇽\nincreíble wow buen qué increíble increíble encanta wow acuerdo wow 🇲🇽🤔🔥🥳\nqué totalmente jaja post acuerdo buen totalmente qué 👏🏻🇲🇽\nincreíble me gracias gracias this 🎉👍🏽😂🔥\nencanta this post love gracias love de encanta increíble gracias jaja ❤️👍🏽🎉👍🏽\nme wow me qué totalmente 🇲🇽🇲🇽\npost gracias de ✨✨👨\u200d👩\u200d👧\nincreíble love de acuerdo wow 😂\ngracias gracias gracias gracias buen totalmente wow gracias qué me buen 😂👍🏽\njaja acuerdo qué buen ✨\nde buen jaja acuerdo qué 💯\nacuerdo gracias post wow encanta jaja 😂🎉🎉\ntotalmente totalmente totalmente encanta buen post buen increíble jaja increíble 😂💯🤔\nde qué me de jaja 🤔🙏\ngreat de encanta 🤔\nde jaja this post jaja great me 🚀❤️✨\ngreat me love gracias', 473),
    ('base64', 'La imagen:\n\n![foto](data:image/jpeg;base64,X/xDiRv6g8mPmz/72oBJ0WPLfSJkIM69/rUf1EkyFWdWnc4Zkbg1sEsiTh+bQFFJ1mkdysPcFyatikTys/OBpCYMONdCaHVnzz+V5fSx4114tPcnqHhw9olr0MkeZe8KUqy7t3ISQyWHzOTrAThodgwSLIEZg8VlO94dzhtb62dXm/VwZGIx7mML53Cqg69NhFEuGSNaQbflGAf7wLjcQbSX1QcBdo0ap046mMdR1Eg/RpE7x2iKuN7cdmZsiF5O++RITkVUzDz2Bm89tzlRZV9yeYzQdq153Zu+bG7BVOcd5WcAN0OtfeNJW9lenpOmSa/EVrd7ryyz+E8isi8E0KXuuODl1JkKHxD9AOtVyk1St7hUVk8iT7oyO52any5xVPAuFFrIc7uicZTZN72gJRGm//hB6i21CYsIbU3mbInyv0snk5PVmI1jhdiAO/cyhvJmY8B8wZlWHEyHKqGLu2SmIanI8qanMIPfxvzRi2/pt/qohSQ1Qi3eP0KarlF4kG9V5eA0yW6Ow3DD9LdIw9DO1Dly27FcQlyoCRM0ckhUjWx8zXNlO58gN73tTv11nc9qbBzRIwtZqa4d/9NjmwZk0Y7FzdXFsb6ZoJ/BoFEaK3+Dl9RibnTeayJgmkrYvoCc3KPS+Klkc+i5lUJ1AwDIIGCNg2jkZa2PkTINsgZT+rT8Tz3bH8s5bsylyizXKO2ljVcnuvwputpGMK716xuduYHVvkP1BEgEc6L/DUohEAWMqgHBxRq5tDllit699MY54HjIwP0BnUllkta8QlRro8VDbCj1hBGHW2r+Wgaih88vDGPyosPdCQnA/3YvJjb1dMX4Fw6vL1hwjAxnrdXJGNtLAeVuhNR89bOOkUrO7t+jpzcz+FltPJdxh8l9la6IvhQg2YEJj3nEtA3PugiEO2o7ZSXF3FbHplxZYpmuqfEH+Jj8HIkO09KAKek8cNh7QI7E0PoABtx0i88y12OAhKQ237WsHytwZYbJxIngcCG1waAP4m4pddspzllnozDgGaYhkS+WRaMbZpDTUZNcETBk7RfsPWDNLveHOmkLF0uuCRFvUHDNKa2dlMG8Dtn5vqPDswTcfqTvy8pBBy781qGN7lGSB2zSiGTduD8UuYy1JivH5RsX1z80XabzfpzT8', 844),
    ('jwt', 'Authorization: Bearer s0MbBe9c1An6srmJJUHTgLPq4evyyCN7Lz1pn0wUlnOxSU5G.MItOhwmT6yltLNEfrwHaZJQJDMe1oC4-MaEsBylFnETleLlg-t9mODxUZuFOS-JOXaVwq0oqsVEVGHz_maV2FaraM6xS1gv4LmFo79eAtH88F76XP7C4dCKFEme7NFa6kJ7scVFYhZsL8pM45b8PXzTOZccBKQCX.VHqjbhDKG2JgXn4PdSAtak9Uy3BEwVEoKGCN66d7aD8\nAuthorization: Bearer LmofDV2xtf87NB-oMUK7ZQ0XHZqenuWA1Q8x8EUB5G0pz3xY.T5ACJt_hFRdyV66nGe_ClKulRsmHg4-Xpp7wLWNSBgrF_V6OqpV_rP1j0Uv3FhYLTZ1fIL_px6TnKMOLZWeBaQKb-Q4lCmBPNx93-fFJpiM_nWZ7hiXoRUC76ex8Vqs6IUBOzG_qfpD9fVR8YKa8OxZ-n74vXEkN.u3HCZfTdCCfCqiILNbJvqfkCDZzlht4JU3N84x79z30\nAuthorization: Bearer ek3AgrBLZMLAZu6YT_Vy0IZdBQC-kYdLJkfWgLNBXYnMtk7t.0zxGoEQj6_NFtP_eYYoqSyMLFvX9M2gXl6Zm8nZZlPU5a8aa6H-4Ivsp3wEBdSGekFHn8mjlFz51Jriaya-UZ-NdnyFmJ5TBgid0jvzZHED3kn0nW6zJD2xlQMeAaMmVzNpgZ3EdUX8VEBB67IqTfRPjqQv55skw.XhRi1MJUzjJVXLjSlTGtydivtkKalUk0ZBeJbfe-K_8\nAuthorization: Bearer z9QpSZG4NBTwLvuQ5N1XY5C9L-aF-kPUQrfHsx39CFpTUGl9.yY41l86lZqtJhrv98LBLJd45v2MkL55jTR67QjczSfDc8JaG-oWPTJsfG0DDKYteSi38vw7ZZh9k3gYC_wuHCr1TM6SviaPjixL3xOMgtDtaOGbdxWRSfxVhLYI132Ymd3ZzkP19Lp68DW3H25a3ERQIZHyc8Cb6.g0XwmbVd3cTDSI2JEmIhXT06KwLJddumORZvfTG1iak\nAuthorization: Bearer tYeEAvqP6iLzHPLJHLPGs5VGiGRJhLq7gu3xWOKXvjSZvRov.hT0vOSDgjEikspzQ6pPiedYWsGs0sL6bj1WDFs-PahJuusiKR7pZQpokNK7xhBb6zOOXGHBR_G2bOOv0HHdkm_EcHZadsn2a14guiA5XnWqbXY0xU98-qs6o2o5i5chLcHNsbMUDLRhFO2kxiek8kfdgy9tAaBYP.WiTSbAF3YLr5qd9-o4_DgGsykTNeUMImHRgHKw1DA-w\nAuthorization:', 924),
]


@pytest.mark.parametrize("name,text,reference", GOLDEN, ids=[g[0] for g in GOLDEN])
def test_estimate_close_to_reference(name, text, reference):
    assert 0.85 <= estimate_tokens(text) / reference <= 1.6


def test_estimate_basics():
    assert estimate_tokens("") == 0
    assert estimate_tokens("hola") >= 1
    short, long = "palabra " * 10, "palabra " * 1000
    assert estimate_tokens(long) > 50 * estimate_tokens(short)          # crece con el texto
    # Mismo número de caracteres, muchos más tokens en japonés que en inglés
    assert estimate_tokens("東" * 300) > 2 * estimate_tokens("a" * 6 + " ") * 300 / 7 / 2
    assert estimate_tokens("\ud800 roto") >= 1                          # no falla con surrogates


def _windows(text, budget):
    parts, offset = [], 0
    while offset is not None:
        p = paginate(text, offset, max_tokens=budget)
        parts.append(p)
        offset = p["next_offset"]
        assert len(parts) < 10_000
    return parts


@pytest.mark.parametrize("text", [
    ("Párrafo de prueba con algo de texto. " * 30 + "\n\n") * 40,
    "東京都は日本の首都である。" * 2000,
    "sin saltos de párrafo " * 5000,
    "x" * 50_000,
])
def test_token_windows_cover_text_and_respect_budget(text):
    budget = 500
    parts = _windows(text, budget)
    assert "".join(p["markdown"] for p in parts) == text                 # sin huecos ni solapes
    assert all(p["tokens_estimated"] <= budget for p in parts)
    assert len(parts) == 1 or all(p["tokens_estimated"] > budget * 0.4 for p in parts[:-1])
    assert parts[-1]["next_offset"] is None and parts[0]["total_tokens_estimated"] == estimate_tokens(text)


def test_token_window_prefers_paragraph_breaks():
    text = ("Una frase cualquiera para rellenar. " * 20 + "\n\n") * 30
    p = paginate(text, 0, max_tokens=700)
    assert p["markdown"].endswith(".") or p["markdown"].endswith(". ")
    assert text[p["next_offset"]:].startswith("\n\n")


def test_tiny_budget_still_advances():
    p = paginate("palabraenorme" * 50, 0, max_tokens=1)
    assert p["next_offset"] and p["next_offset"] > 0


def test_tokens_override_chars_and_zero_means_all():
    text = "palabra " * 4000
    assert paginate(text, 0, 100, max_tokens=0)["next_offset"] == 100   # 0 tokens = usar caracteres
    assert paginate(text, 0, 0, max_tokens=0)["next_offset"] is None
    assert len(paginate(text, 0, 100, max_tokens=300)["markdown"]) > 100


def test_cli_defaults_to_tokens_and_accepts_chars(monkeypatch, capsys):
    body = ("Texto de una página con contenido. " * 30 + "\n\n") * 200

    class Fake(Scraper):
        async def scrape(self, url, **kw):
            return {"success": True, "markdown": body, "url": url}

    monkeypatch.setattr(cli, "Scraper", Fake)
    cli.main(["https://x.test/", "--no-links"])
    d = json.loads(capsys.readouterr().out)
    assert d["truncated"] and DEFAULT_MAX_TOKENS * 0.5 < d["tokens_estimated"] <= DEFAULT_MAX_TOKENS
    assert d["total_tokens_estimated"] == estimate_tokens(body)
    cli.main(["https://x.test/", "--no-links", "--max-tokens", "300", "--offset", str(d["next_offset"])])
    d2 = json.loads(capsys.readouterr().out)
    assert d2["offset"] == d["next_offset"] and d2["tokens_estimated"] <= 300
    cli.main(["https://x.test/", "--no-links", "--max-chars", "1000"])
    assert len(json.loads(capsys.readouterr().out)["markdown"]) <= 1000
    assert cli.main(["https://x.test/", "--max-chars", "10", "--max-tokens", "10"]) == 1
    assert "not allowed with" in json.loads(capsys.readouterr().out)["error"]
    assert cli.main(["https://x.test/", "--max-tokens", "-5"]) == 1
    assert "negativo" in json.loads(capsys.readouterr().out)["error"]


def test_window_never_exceeds_budget_by_rounding():
    # Casos donde sumar costes de dos formas distintas daba max_tokens + 1
    for text, budget in (("---日本3" + "x" * 30, 11), ("한국\n\n" + "\xe9" * 10, 22)):
        for b in range(1, budget + 5):
            p = paginate(text, 0, max_tokens=b)
            assert p["tokens_estimated"] <= b or len(p["markdown"]) == 1


def test_window_does_not_split_words_when_avoidable():
    text = "palabra " * 50 + "internacionalizacion 1234567890 fin\nmas texto " * 50
    for budget in range(5, 120):
        p = paginate(text, 0, max_tokens=budget)
        end = p["next_offset"]
        if end is not None:
            assert not (text[end - 1].isalnum() and text[end].isalnum()), (budget, text[end - 10:end + 10])


def test_oversized_piece_is_split_by_characters():
    blob = "aB3" * 4000          # base64-like: una sola pieza enorme
    p = paginate(blob, 0, max_tokens=100)
    assert 0 < p["next_offset"] < len(blob) and p["tokens_estimated"] <= 100


def test_scripts_and_blobs_are_not_badly_undercounted():
    for name, text, reference in GOLDEN:
        if name in ("hy", "ka", "th", "hi", "emoji", "base64", "jwt"):
            assert estimate_tokens(text) >= 0.95 * reference, name
