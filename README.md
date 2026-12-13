# client-notify

- Aplikácia posiela klientom upozornenia e-mailom.
- Každý druh upozornení je samostatný modul. Prvý modul je vývoz odpadu.
- Beží v Dockeri a kontajnery bežia iba vtedy, keď majú prácu.
- Cron alebo systemd timer každú hodinu spustí kontajner `notifier-cron`, ktorý urobí jeden beh a skončí.
- Web UI (`notifier-web`) spustí Sablier po prihlásení cez Authelia a po 15 minútach bez požiadavky ho zastaví.
- Používateľ si vo Web UI nastaví e-mail a odber každého modulu.
- Admin (skupina `admins` v Authelia) nastaví SMTP, nastavenia modulov a spravuje všetkých používateľov.
- Aplikácia používa iba štandardnú knižnicu Pythonu.

## Moduly

| Modul | Obsah |
|---|---|
| [`odpad`](notifier/modules/odpad/README.md) | Pripomienky vývozu odpadu. Funkcionality sú obce Chorvátsky Grob a Zohor. |

## Funkcionality a povolenia

- Modul môže mať funkcionality, napríklad modul `odpad` má jednu funkcionalitu pre každú obec.
- Každá funkcionalita má vlastné nastavenia v `modules.<modul>.features.<funkcionalita>`.
- Admin zapne alebo vypne funkcionalitu pre všetkých v nastaveniach modulu.
- Admin vyberie moduly a funkcionality už pri pridaní používateľa, neskôr ich zmení v tabe Povolenia.
- Povolenie má dve úrovne: zaškrtávacie pole modulu a pod ním funkcionality modulu.
- Modul s funkcionalitami potrebuje aspoň jednu povolenú funkcionalitu. Zrušené pole modulu zruší všetky jeho funkcionality.
- Nastavenia odberu funkcionality sa zobrazia až po uložení povolenia, aj adminovi v detaile používateľa.
- Používateľ vidí a odoberá iba povolené funkcionality. Nepovolenú funkcionalitu nevidí vôbec, bez povolenia nevidí ani modul.
- Keď admin povolenie modulu alebo funkcionality zruší, aplikácia pri uložení zmaže aj jeho odber.
- Admin má na stránke Moje nastavenia to isté čo každý používateľ: iba povolené moduly a funkcionality.
  Svoje povolenia si nastaví v Používatelia → svoj účet → Povolenia.
- Modul bez funkcionalít vidí iba používateľ, ktorému ho admin povolí (`recipients[].allowed.<modul> = []`).
- Starší `config.json` (odpad iba pre Chorvátsky Grob) prevedie aplikácia sama a existujúcim odberateľom povolí Chorvátsky Grob.

## Logy

- Admin vidí v menu Logy posledných 40 notifikácií: čas, spôsob, príjemcu, predmet a stav.
- Záznam vzniká pri pripomienke e-mailom, notifikácii do mobilu, pozvánke do kalendára a e-maile adminovi, aj pri zlyhaní.
- Každá zmena cez API má záznam so spôsobom „API“: metóda, cesta a telo požiadavky.
- Záznamy sú v `state.json` pod `history`, aplikácia drží posledných 200.
- Testovacie e-maily a skúšobné notifikácie z webu v logoch nie sú.

## Súbory

| Súbor | Obsah |
|---|---|
| `notifier/__main__.py` | Hodinový beh (`python -m notifier`): zavolá každý zapnutý modul, pošle heartbeat do Kumy. |
| `notifier/web.py` | Web UI (`python -m notifier.web`). |
| `notifier/core.py` | Spoločné časti: konfigurácia, stav, zámok, SMTP, Kuma, výpočet času pripomienky, trieda `Module`. |
| `notifier/ui.py` | HTML pomôcky pre Web UI a formuláre modulov. |
| `notifier/modules/` | Moduly. `modules/__init__.py` obsahuje zoznam `MODULES`. |
| `Dockerfile`, `compose.yml` | Image a služby `notifier-web`, `notifier-cron`. |
| `config.example.json` | Vzor konfigurácie. Web UI vytvorí `config.json` samo. |

Adresár `./data` (`/data` v kontajneri, vlastník UID 10001) obsahuje:

| Súbor | Obsah |
|---|---|
| `config.json` | Nastavenia, moduly a používatelia. Zapisuje ho Web UI, číta ho hodinový beh. |
| `smtp_password` | Heslo SMTP. Web UI ho nikdy nezobrazí. |
| `state.json` | Čas posledného behu a stav každého modulu v `modules.<modul>`. |
| `web_secret` | Kľúč pre ochranu formulárov (CSRF). |
| `api_token` | Token API. Bez súboru je API vypnuté. Web UI ho nikdy nezobrazí. |
| `<modul>/` | Súbory modulu, napríklad `odpad/sheets_cache.json`. |

## Konfigurácia

| Kľúč | Obsah |
|---|---|
| `admin_email`, `smtp`, `kuma`, `logging`, `timezone` | Spoločné nastavenia. |
| `web_url` | Adresa Web UI pre odkaz na nastavenia odberu v e-mailoch. Prázdna hodnota = e-mail bez odkazu. |
| `modules.<modul>` | Nastavenia modulu. `enabled: false` modul vypne. |
| `modules.<modul>.features.<funkcionalita>` | Nastavenia funkcionality. `enabled: false` funkcionalitu vypne. |
| `recipients[]` | Používatelia: `id`, `login_email` (e-mail z Authelia, podľa neho Web UI spáruje prihláseného používateľa; používateľ ho nemení, mení ho admin), `email` (adresa na upozornenia, predvolene `login_email`, používateľ si ju môže zmeniť), `name`, `enabled`. Starší záznam bez `login_email` sa páruje podľa `email`, kým ho niekto neuloží. Staré pole `username` sa ignoruje a pri uložení zmizne. |
| `recipients[].allowed.<modul>` | Zoznam funkcionalít modulu, ktoré admin používateľovi povolil. |
| `recipients[].calendar_token` | Tajný token odkazu na kalendár. Web UI ho vytvorí pri prvom odbere s kalendárom. |
| `recipients[].subscriptions.<modul>` | Odber používateľa v module. Bez kľúča používateľ modul neodoberá. |

## Predpoklady na hostiteľovi

- Docker s Compose v2.
- Traefik v3.6 alebo novší, pripojený na sieť `proxy`, s pluginom Sablier.
- Sablier ako samostatná služba na sieti `proxy` s Docker providerom (`sablierapp/sablier`, port 10000).
- Authelia ako forwardAuth middleware v Traefiku.
- Middleware Authelia posiela hlavičky `Remote-User`, `Remote-Groups`, `Remote-Email`, `Remote-Name`.

Statická konfigurácia Traefiku potrebuje plugin Sablier:

```yaml
experimental:
  plugins:
    sablier:
      moduleName: "github.com/sablierapp/sablier-traefik-plugin"
      version: "v1.5.1"
```

Middleware Authelia potrebuje tieto hlavičky (príklad pre dynamickú konfiguráciu):

```yaml
http:
  middlewares:
    authelia:
      forwardAuth:
        address: "http://authelia:9091/api/authz/forward-auth"
        trustForwardHeader: true
        authResponseHeaders: ["Remote-User", "Remote-Groups", "Remote-Email", "Remote-Name"]
```

## Prístup

- Prístup majú členovia skupiny `NOTIFIER_USER_GROUP` a skupiny `NOTIFIER_ADMIN_GROUP` (predvolene `admins`).
- Správu (Používatelia, Nastavenia) vidia iba členovia skupiny `admins`.

Pravidlo v `access_control` v konfigurácii Authelia:

```yaml
access_control:
  rules:
    - domain: client-notify.example.com
      policy: one_factor        # alebo two_factor
      subject:
        - "group:client-notify"
        - "group:admins"
    - domain: client-notify.example.com
      policy: deny
```

- Dajte tieto pravidlá pred širšie pravidlá, napríklad `*.example.com`, lebo Authelia použije prvé zhodné pravidlo.
- Authelia zamietne iných používateľov skôr, ako Sablier kontajner spustí.
- Web UI kontroluje skupinu aj samo a iným používateľom vráti 403.

### Spôsoby upozornenia

- Používateľ si v odbere zvolí jeden alebo viac spôsobov upozornenia (`channels`).

| Kľúč | Vo formulári | Obsah |
|---|---|---|
| `email` | E-mail | Pripomienka e-mailom v čase pripomienky (predvolené). |
| `push` | Mobil (ntfy) | Notifikácia do mobilnej aplikácie ntfy v čase pripomienky. |
| `invite` | Pozvánka do kalendára (e-mail) | Pozvánka e-mailom, kalendár príjemcu pridá udalosť sám. |
| `calendar` | Kalendár (odkaz) | Tajný ICS odkaz, ktorý si používateľ pridá do kalendára. |

### Mobil (ntfy)

- Pri prvom uložení odberu s týmto spôsobom dostane príjemca tajnú tému (`recipients[].push_topic`).
- Tab Mobil ukáže tému, odkaz a aplikácie ntfy. Tlačidlo pošle návod s témou e-mailom, druhé pošle skúšobnú notifikáciu.
- Server je v nastaveniach admina (tab Mobil), predvolený je verejný `https://ntfy.sh`. Ten vidí text upozornení.
- Server s prístupovými právami potrebuje token. Aplikácia ho ukladá do súboru `ntfy_token` vedľa `config.json`.
- Odoslané notifikácie sú v `state.json` pod rovnakým kľúčom ako e-maily s príponou `|push`.
- Pri prvom zlyhaní notifikácie dostane admin e-mail. Aplikácia ju skúša znova pri každom behu až do času vývozu.
- Notifikácia, ktorá neodíde do času vývozu, je v e-maile adminovi o zmeškaných pripomienkach (označená „(mobil)“).

### Pozvánka do kalendára (e-mail)

- Každý hodinový beh porovná udalosti na najbližších 60 dní s odoslanými pozvánkami v `state.json` (`invites`).
- Nová udalosť dostane pozvánku (`METHOD:REQUEST`).
- Zmenený čas alebo text pošle aktualizáciu s rovnakým UID a vyšším `SEQUENCE`. Kalendár udalosť presunie.
- Zrušený termín pošle zrušenie (`METHOD:CANCEL`). Kalendár udalosť zmaže.
- Zrušenie dostanú aj budúce udalosti príjemcu, ktorý zruší tento spôsob, stratí povolenie, je vypnutý alebo zmazaný.
- Pri zmene e-mailu dostane stará adresa zrušenie a nová adresa pozvánky.
- Web UI spustí synchronizáciu pozvánok na pozadí hneď po uložení odberu, zmazaní používateľa a uložení nastavení.
  Zrušenie a nové pozvánky tak nečakajú na hodinový beh. Synchronizácia čaká na zámok hodinového behu.
- Jedna pozvánka je jeden e-mail. Po zapnutí príde naraz pozvánka na každú udalosť v najbližších 60 dňoch.
- Organizátor pozvánky je adresa odosielateľa zo SMTP (`From`).
- Google pridá pozvánku sám podľa nastavenia „Pridávať pozvánky do kalendára“ (Nastavenia → Nastavenia udalostí).
- Upozornenie pri pozvánke určuje kalendár príjemcu, napríklad Google 10 minút pred začiatkom.
- Odoslanie, ktoré zlyhá, sa zopakuje pri ďalšom behu.
- Beh s `--module` pozvánky nesynchronizuje.

### Kalendár (ICS odkaz)

- S kalendárom (odkaz) dostane používateľ tajný odkaz `https://<doména>/cal/<token>.ics` (Moje nastavenia → Kalendár).
- Odkaz vždy vráti aktuálne termíny. Zrušený termín z kalendára zmizne a zmenený termín sa presunie.
- Udalosť trvá 1 minútu v čase každej pripomienky a má upozornenie na začiatku.
- Rýchlosť obnovy určuje aplikácia kalendára: Google 8 až 24 hodín, Outlook približne 3 hodiny, Apple podľa nastavenia.
- Google upozornenia z ICS odkazu môže ignorovať.
- Tlačidlo „Vytvoriť nový odkaz“ zruší starý odkaz. Admin ho vie použiť aj pre iného používateľa.
- Router `notifier-cal` v `compose.yml` púšťa cestu `/cal/` bez Authelia. Chráni ju iba token (24 náhodných bajtov).
- Sablier na tejto ceste používa stratégiu `blocking`, aby aplikácia kalendára dostala ICS aj pri zastavenom kontajneri.
- Log aplikácie zapisuje cestu ako `/cal/***`. Prístupový log Traefiku token obsahuje, ak ho zapisuje.
- Kanál kalendár nemá kontrolu zmeškaných pripomienok, lebo aplikácia nevie, kedy kalendár upozornil.

### API

- API mení údaje modulov bez prihlásenia cez Authelia, napríklad náhradné termíny modulu odpad.
- Cesta je `/api/<modul>/...`. Telo požiadavky aj odpoveď sú JSON.
- Admin uloží token v Nastavenia → API. Token má aspoň 32 znakov, napríklad z príkazu `openssl rand -hex 32`.
- Bez tokenu je API vypnuté a každá požiadavka dostane 404.
- Každá požiadavka posiela hlavičku `Authorization: Bearer <token>`. Chýbajúci alebo nesprávny token dostane 401.
- Aplikácia porovná token v konštantnom čase a nezapíše ho do logu.
- Router `notifier-api` v `compose.yml` púšťa cestu `/api/` bez Authelia.
- Middleware `notifier-api-rate` (rateLimit) obmedzí počet požiadaviek.
- Každá zmena uloží `config.json`, zapíše záznam do Logy a spustí synchronizáciu pozvánok.
- Rozhranie modulu odpad je v [`notifier/modules/odpad/README.md`](notifier/modules/odpad/README.md#náhradné-termíny).

## Inštalácia

1. Skopírujte repozitár na hostiteľa.
2. V `compose.yml` upravte doménu, sieť `proxy`, middleware Authelia, `sablierUrl` a skupiny.
3. Vytvorte `data` s vlastníkom 10001: `install -d -o 10001 -g 10001 -m 700 data`.
4. Zostavte image: `docker compose build`.
5. Vytvorte kontajner Web UI bez spustenia: `docker compose up --no-start notifier-web`.
6. Otvorte Web UI ako člen skupiny `admins`.
7. V časti **Nastavenia** zadajte e-mail admina, SMTP a push URL z Kumy.
8. Kliknite na **Poslať testovací e-mail adminovi**.
9. Spustite prvý beh s periodickými úlohami modulov: `docker compose run --rm -T notifier-cron python -m notifier --force odpad.tables --force odpad.page`.
10. Spúšťajte beh každú hodinu, napríklad z cronu: `5 * * * * cd <adresár> && docker compose run --rm -T notifier-cron`.

- Sablier zastaví `notifier-web` po `sessionDuration` (15 minút) bez požiadavky.
- Pri ďalšom prihlásení Sablier ukáže stránku „štartuje sa“ a kontajner spustí.
- Kontajner `notifier-web` nemá zverejnený port, prístup je iba cez Traefik.
- Po pridaní novej domény spustite `notifier-web` raz ručne, aby Traefik vyžiadal certifikát.

## Príkazy v kontajneri

| Príkaz | Účinok |
|---|---|
| `docker compose run --rm -T notifier-cron` | Jeden bežný beh. |
| `... notifier-cron python -m notifier --list jan@example.com` | Termíny príjemcu zo všetkých modulov. |
| `... notifier-cron python -m notifier --dry-run --now 2026-12-10T18:05` | Simulácia bez odoslania. |
| `... notifier-cron python -m notifier --module odpad` | Beh iba jedného modulu. |
| `... notifier-cron python -m notifier --force odpad.page` | Periodická úloha modulu hneď. |
| `... notifier-cron python -m notifier --test-mail` | Testovací e-mail adminovi. |

## Uptime Kuma

- Vytvorte monitor typu **Push** a vložte jeho URL do `config.json` → `kuma.push_url`.
- Web UI toto pole nemá. Bez URL beh heartbeat neposiela.
- Nastavte interval 3600 s a retry aspoň 1, lebo beh je raz za hodinu.
- Beh pošle jeden heartbeat so stavom všetkých modulov.
- Beh pošle `status=down`, keď niektorý modul zlyhá alebo zlyhá SMTP.
- Bez nastaveného e-mailu admina sa beh nespustí a Kuma nedostane heartbeat.

## Logy

- Docker zapíše logy kontajnerov do json-file. Centrálny zber logov ich môže zobrať odtiaľ.
- Každý modul píše do loggera `notifier.<modul>`.

## Nový modul

1. Vytvorte balík `notifier/modules/<modul>/` s triedou `Module` (podtrieda `notifier.core.Module`).
2. Nastavte `key` a `title` a prepíšte metódy, ktoré modul potrebuje.
3. Pridajte modul do `MODULES` v `notifier/modules/__init__.py`.

| Metóda | Účel |
|---|---|
| `default_settings`, `resolve_settings` | Predvolené nastavenia a cesty k súborom modulu. |
| `subscription_errors` | Kontrola odberu používateľa. |
| `run(ctx)` | Práca jedného behu. Vráti `(ok, poznámky)`. `ctx` má nastavenia, stav, mailer, čas a odberateľov. |
| `upcoming` | Najbližšie udalosti odberu pre Web UI, `--list` a testovací e-mail. |
| `form_html`, `form_parse` | Formulár odberu vo Web UI. |
| `settings_html`, `settings_parse`, `status_rows` | Nastavenia a stav modulu na stránke admina. |
| `api` | Požiadavky na `/api/<modul>/...`. Vráti `(status, JSON, zmena)`, chybu oznámi výnimkou `core.ApiError`. |

- `core.due_reminder` vypočíta, ktorá pripomienka je teraz na rade.
- `ui.reminder_rows` a `ui.parse_reminders` dajú modulu rovnakú tabuľku pripomienok.

## Testy

- Testy sú v priečinku `tests/` a používajú iba `unittest` a `unittest.mock` zo štandardnej knižnice.
- Beh netreba sieť ani skutočný SMTP: testy nahradia `core.http_get` a `core.Mailer.send`.
- Spustite celú sadu príkazom `python -X utf8 -m unittest discover -s tests -t .` z koreňa repozitára.
- Spustite iba jeden súbor príkazom `python -X utf8 -m unittest tests.test_odpad`.
- Fixtúry (tabuľka Google Sheets, HTML tabuľka Zohor, malé kalendáre) sú v `tests/fixtures/`.
- Každá nová funkcia alebo metóda v `notifier/` potrebuje aspoň jeden nový test.
- Pokrytie zmerajte nástrojom coverage.py (`pip install coverage`, mimo image):
  `python -X utf8 -m coverage run --branch --source=notifier -m unittest discover -s tests -t .`,
  potom `python -m coverage report -m`.
