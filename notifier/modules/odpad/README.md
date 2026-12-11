# Modul odpad

- Modul posiela pripomienky vývozu odpadu.
- Každá obec je samostatná funkcionalita s vlastnými nastaveniami, stavom a odberom.
- Admin povolí obec používateľovi v jeho detaile (Web UI → Používatelia → Povolenia).

| Obec | Kľúč | Zdroj | Záložné termíny |
|---|---|---|---|
| Chorvátsky Grob | `chorvatsky_grob` | [Odpadový kalendár obce](https://www.chorvatskygrob.sk/21931/odpadovy-kalendar): 2 PDF a 2 tabuľky Google Sheets | `calendar_data.json` (PDF 2026 a 2027) |
| Zohor | `zohor` | [Komunálny odpad](https://www.obeczohor.sk/18908/komunalny-odpad): HTML tabuľka na stránke a PDF rozpis | `zohor_data.json` (tabuľka 2026) |

## Zdroje termínov

1. Tabuľka obce na daný rok a oblasť, ak ju modul aspoň raz stiahol.
2. Záložný súbor obce (`calendar_data.json`, `zohor_data.json`), ak tabuľka na daný rok neexistuje.
3. Náhradné termíny admina presunú alebo zrušia jednotlivé dátumy z bodu 1 alebo 2.

- Modul sťahuje tabuľky každých N dní (Web UI → Nastavenia → obec, predvolene 7).
- Keď sťahovanie zlyhá, modul používa lokálnu kópiu a skúsi to znova o 24 hodín.
- Lokálna kópia je `data/odpad/sheets_cache.json` (Chorvátsky Grob) a `data/odpad/zohor/tables_cache.json` (Zohor).
- Pri prvom zlyhaní a po oprave dostane admin e-mail.
- Keď obec zmení tabuľku, admin dostane e-mail so zoznamom zmenených dátumov.
- Modul kontroluje PDF každých N hodín (Web UI → Nastavenia → obec, predvolene 24).
- Pri Zohore modul sleduje iba PDF rozpisu vývozu.
- Keď obec zmení PDF, e-mail dostane admin aj odberatelia tejto obce.
- Keď pre rok o 30 dní nie sú údaje pre niektorý odber, admin dostane e-mail.
- Každý beh porovná termíny v tabuľke so záložným súborom obce.
- Keď sa termíny líšia, admin dostane jeden e-mail `Odpad <obec>: tabuľka a PDF sa nezhodujú` so zoznamom dátumov.
- Nový e-mail príde iba vtedy, keď sa zoznam rozdielov zmení.
- Admin e-maily majú v predmete názov obce, napríklad `Odpad Zohor: ...`.
- Obec bez povolených odberateľov beh preskočí.
- Každý používateľ má v odbere obce čas vývozu (`collection_at`, predvolene 05:00 v deň vývozu).
- Pripomienka ide pri každom behu po svojom čase, kým nepríde čas vývozu, napríklad aj po zlyhaní SMTP.
- Od času vývozu sa pripomienka nepošle. Admin dostane e-mail so zoznamom zmeškaných pripomienok, príjemcom a chybou.
- Formulár neuloží pripomienku v deň vývozu s časom od času vývozu a povie, ktorý čas treba zmeniť.
- Pripomienka ide ako HTML e-mail s textovou verziou (`multipart/alternative`).
- HTML verzia má kartu pre každý druh odpadu s farbou nádoby, pokyn s časom vývozu a odkaz na stránku obce.
- Pätička odkazuje na nastavenia odberu, keď admin vyplní `web_url`.
- Odber obce má spôsob upozornenia `channels`: `email`, `invite`, `calendar` v ľubovoľnej kombinácii (predvolene `email`).
- E-mailové pripomienky, kontrola zmeškaných pripomienok a e-mail o zmene PDF idú iba odberom s `email`.
- Odber s `calendar` má v ICS kalendári udalosť v čase každej pripomienky, 30 dní dozadu a 400 dní dopredu.
- Odber s `invite` dostane rovnaké udalosti ako pozvánky e-mailom na najbližších 60 dní.
- Druhy odpadu s rovnakým dňom vývozu a rovnakým časom pripomienky sú v jednej udalosti.
- `--force odpad.tables` stiahne tabuľky hneď, `--force odpad.page` skontroluje PDF hneď (všetky obce).

## Druhy odpadu – Chorvátsky Grob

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

## Druhy odpadu – Zohor

| Kľúč | Stĺpec tabuľky | Obsah |
|---|---|---|
| `zko` | Interval zvozu 1 x mesačne (`M1`), 2 x mesačne (`M2`) | Zmesový komunálny odpad |
| `plast` | Plasty | Plasty |
| `papier` | Papier | Papier |

- Zohor má jednu oblasť. Formulár ju nezobrazuje.
- Riadok tabuľky s iným rokom, ako má väčšina tabuľky, modul opraví na rok tabuľky a zapíše varovanie do logu.

## Odber v config.json

```json
"allowed": {"odpad": ["chorvatsky_grob", "zohor"]},
"subscriptions": {
  "odpad": {
    "chorvatsky_grob": {
      "types": ["zko", "plast", "akcie"],
      "zko": {"area": "chgrob", "frequency": "F26"},
      "reminders": [{"days_before": 1, "at": "18:00"}],
      "collection_at": "05:00",
      "reminders_by_type": {"akcie": [{"days_before": 3, "at": "18:00"}]}
    },
    "zohor": {
      "types": ["zko", "plast"],
      "zko": {"area": "zohor", "frequency": "M2"},
      "reminders": [{"days_before": 1, "at": "19:00"}],
      "channels": ["email", "invite"]
    }
  }
}
```

## Náhradné termíny

- Obec niekedy oznámi náhradné termíny iba v novinke, napríklad cez sviatky. Tabuľka ani PDF ich nemajú.
- Admin zadá náhradný termín v Nastavenia → Moduly → obec → Náhradné termíny, alebo cez API.
- Web UI ukáže náhradné termíny ako tabuľku. Klik na riadok otvorí úpravu, tlačidlo „+ Pridať náhradný termín“ pridá riadok, Uložiť zmeny uloží.
- Náhradný termín presunie všetky vývozy z pôvodného dňa na náhradný deň.
- Výber druhov odpadu alebo časti obce presun obmedzí. Bez výberu platí pre všetky druhy vývozu a celú obec.
- Zberný dvor (`seko`) a jednorazové akcie (`akcie`) náhradný termín nepresunie.
- Náhradný termín má ešte voliteľnú poznámku.
- Bez náhradného dátumu a so zrušením („Vývoz sa ruší“) modul pôvodný termín iba odstráni.
- Náhradný termín platí pre pripomienky e-mailom, mobil, ICS kalendár, pozvánky a prehľad vo Web UI.
- Pripomienka pri presunutom termíne má text „náhradný termín za <pôvodný dátum>“.
- Časť obce prázdna znamená celú obec.
- Termín s časťou obce platí pre odbery tejto časti a pre odbery bez časti obce.
- Keď odber v pôvodný dátum nemá vývoz, náhradný termín preň nič nezmení, napríklad F26 v inom týždni.
- Náhradný dátum môže byť v inom roku ako pôvodný.
- Dva termíny s rovnakým pôvodným dátumom, druhom odpadu a časťou obce formulár ani API neuloží.
- Termíny sú v `config.json` v `modules.odpad.features.<obec>.overrides`.
- Starý termín ostane v zozname, kým ho admin nezmaže. Termín v minulosti už nič nemení.

```json
"overrides": [
  {"id": "3f9a0c1b", "from": "2026-12-24", "to": "2026-12-23", "types": ["zko"], "area": "chgrob",
   "note": "oznam obce 2026-12"},
  {"id": "7d21e4aa", "from": "2026-12-25", "to": "2026-12-27", "types": [], "area": "", "note": ""}
]
```

### API

| Požiadavka | Účinok |
|---|---|
| `GET /api/odpad/overrides` | Zoznam náhradných termínov každej obce. |
| `POST /api/odpad/overrides` | Pridá jeden termín. Odpoveď `201` obsahuje termín s `id`. |
| `DELETE /api/odpad/overrides/<id>` | Zmaže termín. |

- Telo `POST`: `obec`, `from`, `to` alebo `"cancel": true`, voliteľne `types` (prázdne = všetky), `area` a `note`.
- Chybný termín dostane `400`, termín v konflikte so starým dostane `409`. Odpoveď má text chyby v `error`.

```sh
curl -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"obec": "chorvatsky_grob", "from": "2026-12-24", "to": "2026-12-23"}' \
  https://client-notify.example.com/api/odpad/overrides
```

## Zmena PDF

1. Modul pošle e-mail `[client-notify] Odpad <obec>: zmena odpadového kalendára`.
2. Prepíšte termíny do záložného súboru obce podľa PDF.
3. Zostavte image znova: `docker compose build`.
