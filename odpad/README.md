# odpad-notifier

- Aplikácia posiela e-mailové pripomienky vývozu odpadu v obci Chorvátsky Grob.
- Beží v Dockeri a kontajnery bežia iba vtedy, keď majú prácu.
- Cron alebo systemd timer každú hodinu spustí kontajner `odpad-cron`, ktorý urobí jeden beh a skončí.
- Web UI (`odpad-web`) spustí Sablier po prihlásení cez Authelia a po 15 minútach bez požiadavky ho zastaví.
- Používateľ si vo Web UI nastaví e-mail, odber a čas pripomienky.
- Admin (skupina `admins` v Authelia) nastaví SMTP, intervaly kontrol a spravuje všetkých používateľov.
- Aplikácia používa iba štandardnú knižnicu Pythonu.

## Súbory

| Súbor | Obsah |
|---|---|
| `odpad.py` | Beh z cronu: pripomienky, tabuľky, kontrola PDF, Kuma. |
| `webui.py` | Web UI. |
| `calendar_data.json` | Záložné termíny z PDF kalendárov 2026 a 2027. |
| `Dockerfile`, `compose.yml` | Image a služby `odpad-web`, `odpad-cron`. |
| `config.example.json` | Vzor konfigurácie. Web UI vytvorí `config.json` samo. |

Adresár `./data` (`/data` v kontajneri, vlastník UID 10001) obsahuje:

| Súbor | Obsah |
|---|---|
| `config.json` | Nastavenia a používatelia. Zapisuje ho Web UI, číta ho `odpad-cron`. |
| `smtp_password` | Heslo SMTP. Web UI ho nikdy nezobrazí. |
| `state.json` | Odoslané pripomienky a čas posledných kontrol. |
| `sheets_cache.json` | Lokálna kópia tabuliek obce. |
| `web_secret` | Kľúč pre ochranu formulárov (CSRF). |

## Zdroje termínov

1. Tabuľka obce na daný rok a oblasť, ak ju aplikácia aspoň raz stiahla.
2. `calendar_data.json`, ak tabuľka na daný rok neexistuje.

- Aplikácia sťahuje tabuľky každých N dní (Web UI → Nastavenia, predvolene 7).
- Keď sťahovanie zlyhá, aplikácia používa lokálnu kópiu a skúsi to znova o 24 hodín.
- Pri prvom zlyhaní a po oprave dostane admin e-mail.
- Keď obec zmení tabuľku, admin dostane e-mail so zoznamom zmenených dátumov.
- Aplikácia kontroluje PDF každých N hodín (Web UI → Nastavenia, predvolene 24).
- Keď obec zmení PDF, e-mail dostane admin aj všetci príjemcovia.
- Keď pre rok o 30 dní nie sú údaje pre niektorý odber, admin dostane e-mail.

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
- Cron beží raz za hodinu, preto Web UI ponúka čas pripomienky po celých hodinách.

## Predpoklady na hostiteľovi

- Docker s Compose v2.
- Traefik v3.6 alebo novší, pripojený na sieť `proxy`.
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

- Web UI beží na `https://odpad.example.com`.
- Prístup majú členovia skupín `odpad` a `admins` v Authelia.
- Správu (Používatelia, Nastavenia) vidia iba členovia skupiny `admins`.

Pravidlo v `access_control` v konfigurácii Authelia:

```yaml
access_control:
  rules:
    - domain: odpad.example.com
      policy: two_factor        # alebo one_factor
      subject:
        - "group:odpad"
        - "group:admins"
    - domain: odpad.example.com
      policy: deny
```

- Dajte tieto pravidlá pred širšie pravidlá, napríklad `*.example.com`, lebo Authelia použije prvé zhodné pravidlo.
- Authelia zamietne iných používateľov skôr, ako Sablier kontajner spustí.
- Web UI kontroluje skupinu aj samo (`ODPAD_USER_GROUP=odpad`) a iným používateľom vráti 403.

## Inštalácia

- Sablier musí bežať ako samostatná služba na sieti `proxy` s Docker providerom (`sablierapp/sablier`, port 10000).

1. Skopírujte priečinok na hostiteľa.
2. V `compose.yml` upravte doménu, sieť `proxy`, middleware Authelia a `sablierUrl`.
3. Vytvorte `data` s vlastníkom 10001: `install -d -o 10001 -g 10001 -m 700 data`.
4. Zostavte image: `docker compose build`.
5. Vytvorte kontajner Web UI bez spustenia: `docker compose up --no-start odpad-web`.
6. Otvorte Web UI ako člen skupiny `admins`.
7. V časti **Nastavenia** zadajte e-mail admina, SMTP a push URL z Kumy.
8. Kliknite na **Poslať testovací e-mail adminovi**.
9. Stiahnite tabuľky a uložte prvý stav PDF: `docker compose run --rm -T odpad-cron python /app/odpad.py --refresh-tables --check-page`.
10. Spúšťajte beh každú hodinu, napríklad z cronu: `5 * * * * cd <adresár> && docker compose run --rm -T odpad-cron`.

- Sablier zastaví `odpad-web` po `sessionDuration` (15 minút) bez požiadavky.
- Pri ďalšom prihlásení Sablier ukáže stránku „štartuje sa“ a kontajner spustí.
- Kontajner `odpad-web` nemá zverejnený port, prístup je iba cez Traefik.
- Po pridaní novej domény spustite `odpad-web` raz ručne, aby Traefik vyžiadal certifikát.

## Príkazy v kontajneri

| Príkaz | Účinok |
|---|---|
| `docker compose run --rm -T odpad-cron` | Jeden bežný beh. |
| `... odpad-cron python /app/odpad.py --list jan@example.com` | Termíny príjemcu a zdroj (`tabuľka`/`PDF`). |
| `... odpad-cron python /app/odpad.py --dry-run --now 2026-12-10T18:05` | Simulácia bez odoslania. |
| `... odpad-cron python /app/odpad.py --test-mail` | Testovací e-mail adminovi. |

## Uptime Kuma

- Vytvorte monitor typu **Push** a vložte jeho URL vo Web UI → Nastavenia.
- Nastavte interval 3600 s a retry aspoň 1, lebo beh je raz za hodinu.
- Aplikácia pošle `status=down` pri chybe SMTP, pri chybe behu a po 24 neúspešných kontrolách PDF.
- Bez nastaveného e-mailu admina sa beh nespustí a Kuma nedostane heartbeat.

## Logy

- Docker zapíše logy kontajnerov do json-file. Centrálny zber logov ich môže zobrať odtiaľ.
- `logging.syslog: true` v konfigurácii posiela logy behu aj do syslogu.

## Zmena PDF

1. Aplikácia pošle e-mail `[odpad-notifier] Zmena odpadového kalendára`.
2. Prepíšte termíny do `calendar_data.json` podľa farieb v PDF.
3. Zostavte image znova: `docker compose build`.
