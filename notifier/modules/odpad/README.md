# Modul odpad

- Modul posiela pripomienky vývozu odpadu v obci Chorvátsky Grob.
- Zdrojom je [odpadový kalendár obce](https://www.chorvatskygrob.sk/21931/odpadovy-kalendar): 2 PDF a 2 tabuľky Google Sheets.
- `calendar_data.json` obsahuje záložné termíny z PDF kalendárov 2026 a 2027.

## Zdroje termínov

1. Tabuľka obce na daný rok a oblasť, ak ju modul aspoň raz stiahol.
2. `calendar_data.json`, ak tabuľka na daný rok neexistuje.

- Modul sťahuje tabuľky každých N dní (Web UI → Nastavenia, predvolene 7).
- Keď sťahovanie zlyhá, modul používa lokálnu kópiu `data/odpad/sheets_cache.json` a skúsi to znova o 24 hodín.
- Pri prvom zlyhaní a po oprave dostane admin e-mail.
- Keď obec zmení tabuľku, admin dostane e-mail so zoznamom zmenených dátumov.
- Modul kontroluje PDF každých N hodín (Web UI → Nastavenia, predvolene 24).
- Keď obec zmení PDF, e-mail dostane admin aj všetci odberatelia modulu.
- Keď pre rok o 30 dní nie sú údaje pre niektorý odber, admin dostane e-mail.
- Každý beh porovná termíny ZKO, BIO, KU, PKV a PAP v tabuľke s `calendar_data.json`.
- Keď sa termíny líšia, admin dostane jeden e-mail `Odpad: tabuľka a PDF sa nezhodujú` so zoznamom dátumov.
- Nový e-mail príde iba vtedy, keď sa zoznam rozdielov zmení.
- Každý používateľ má v odbere čas vývozu (`collection_at`, predvolene 05:00 v deň vývozu).
- Pripomienka ide pri každom behu po svojom čase, kým nepríde čas vývozu, napríklad aj po zlyhaní SMTP.
- Od času vývozu sa pripomienka nepošle. Admin dostane e-mail so zoznamom zmeškaných pripomienok, príjemcom a chybou.
- Formulár neuloží pripomienku v deň vývozu s časom od času vývozu a povie, ktorý čas treba zmeniť.
- Pripomienka ide ako HTML e-mail s textovou verziou (`multipart/alternative`).
- HTML verzia má kartu pre každý druh odpadu s farbou nádoby, pokyn s časom vývozu a odkaz na kalendár obce.
- Pätička odkazuje na nastavenia odberu, keď admin vyplní `web_url`.
- `--force odpad.tables` stiahne tabuľky hneď, `--force odpad.page` skontroluje PDF hneď.

## Druhy odpadu

| Kľúč | Kód obce | Obsah | Zdroj |
|---|---|---|---|
| `zko` | F52/F26/F12/F6 | Zmesový komunálny odpad | Tabuľka, záloha pravidlo z PDF |
| `bio` | BIO | Zelený odpad zo záhrad | Tabuľka, záloha PDF |
| `ku` | KU | Kuchynský odpad a jedlé oleje | Tabuľka, záloha `calendar_data.json` |
| `plast` | PKV | Plasty, kompozity, kovové obaly | Tabuľka, záloha PDF |
| `papier` | PAP | Papier a kartón | Tabuľka, záloha PDF |
| `papier_1100l` | PAP | Papier, iba 1100 l nádoby (bytové domy, školy) | PDF |
| `seko` | SEKO | Zberný dvor: dni zatvorenia a iné otváracie hodiny | Iba tabuľka |
| `akcie` | – | Jednorazové akcie (vianočné stromčeky, textil, objemný odpad) | Iba tabuľka |

- Oblasť `chgrob` je Chorvátsky Grob – pôvodná časť (štvrtok), `cvoda` je Čierna Voda (piatok).
- Oblasť určuje aj tabuľku, z ktorej idú ostatné termíny.
- `seko` pripomína iba odchýlky od bežných hodín (Po–Pi 7–17, So 9–13, Ne zatvorené).

## Odber v config.json

```json
"subscriptions": {
  "odpad": {
    "types": ["zko", "plast", "akcie"],
    "zko": {"area": "chgrob", "frequency": "F26"},
    "reminders": [{"days_before": 1, "at": "18:00"}],
    "collection_at": "05:00",
    "reminders_by_type": {"akcie": [{"days_before": 3, "at": "18:00"}]}
  }
}
```

## Zmena PDF

1. Modul pošle e-mail `[client-notify] Odpad: zmena odpadového kalendára`.
2. Prepíšte termíny do `calendar_data.json` podľa farieb v PDF.
3. Zostavte image znova: `docker compose build`.
