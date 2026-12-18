# XML-telefoonboek (Cisco + Yealink) uit MariaDB, met Google-import

```
phonebook/
├── schema.sql                 database, tabel, gebruikers, interne toestellen
├── phonebook.php              serveert de XML (webroot)
├── contacts.php               webpagina met alle contacten (webroot)
├── common.php                 gedeelde config en netwerkcontrole (webroot)
├── config.example.php         voorbeeld voor config.php (DB-gegevens, instellingen)
└── import/                    NIET in de webroot, bv. /opt/phonebook-import
    ├── google_import.py
    └── import.ini.example
```

## 1. Database

```bash
# eerst de wachtwoorden in schema.sql aanpassen
sudo mysql < schema.sql
```

Interne toestellen (402, 400, 200, 300, 600) staan erin als `source='manual'`;
de import blijft daar vanaf. Eigen contacten toevoegen kan gewoon met SQL:

```sql
INSERT INTO phonebook.contacts (name, grp, mobile) VALUES ('Buurman', 'Overig', '0612345678');
```

## 2. Webserver

```bash
sudo apt install php-mysql            # PDO-driver voor MariaDB
sudo mkdir -p /var/www/html/phonebook
sudo cp phonebook.php contacts.php common.php /var/www/html/phonebook/
sudo cp config.example.php /var/www/html/phonebook/config.php   # wachtwoord invullen
sudo chmod 640 /var/www/html/phonebook/config.php
sudo chown root:www-data /var/www/html/phonebook/config.php
```

In de browser: `http://192.168.0.7/phonebook/contacts.php` (zoeken op naam of nummer, nummers zijn aanklikbaar).

Test: `curl 'http://192.168.0.7/phonebook/phonebook.php?type=yealink'`

Alleen 192.168.0.0/24 mag erbij (`allow_cidr` in config.php). Komen de Cisco's via de VPN
binnen met een ander adres, voeg dat subnet toe.

## 3. Telefoons

**Cisco (7975 / 8865)**, in `SEP<MAC>.cnf.xml` binnen `<device>`:

```xml
<directoryURL>http://192.168.0.7/phonebook/phonebook.php?type=cisco</directoryURL>
```

De Contacten-knop toont dan een menu: Zoeken, Alle contacten en een regel per groep.
Per pagina staan 32 regels, met Volgende/Vorige. Een contact met meerdere nummers krijgt
een regel per nummer, bv. `Oma (Mobiel)`. De uitvoer is ISO-8859-1 (veilig voor de 7975).

**Yealink (T48S, kantoor 600)**, in de `.cfg`:

```
features.remote_phonebook.enable = 1
features.remote_phonebook.flash_time = 3600
remote_phonebook.data.1.name = Huijsman
remote_phonebook.data.1.url = http://192.168.0.7/phonebook/phonebook.php?type=yealink
```

Opties achter de URL:
- `&group=Familie` toont alleen een groep (handig als tweede telefoonboek, `data.2`)
- `&format=book` geeft het `YealinkIPPhoneBook`-formaat met een submenu per groep
- `&q=#SEARCH` laat de server zoeken (bij firmware die `#SEARCH` invult)

Met `features.remote_phonebook.enable = 1` toont de Yealink ook de naam bij inkomende gesprekken.

**Gigaset N510 IP PRO (DECT, S650H PRO-handsets)**, in de webinterface van de basis onder
*Instellingen → Telefoonboeken → Online telefoonboek*, bij een extra provider (XML):

- Servernaam / URL: `http://192.168.0.7/phonebook/phonebook.php` (zonder `?type=`; de basis voegt zelf
  `?command=get_list&type=pb&ln=…` toe)
- Gebruikersnaam en wachtwoord leeg laten
- Telefoonboek activeren, en bij *Weergave naam beller* het online telefoonboek kiezen voor naamweergave
  bij inkomende gesprekken (de basis vraagt dan `hm=<nummer>&reqsrc=auto`)

Op de handset: lang op de telefoonboektoets (pijl omlaag) → online telefoonboek kiezen. Zoeken op beginletters
werkt op elk woord van de naam (`H*` vindt "Huisarts" en "Huiskamer", `M*` ook "Huisarts Middelburg").
Werk komt in `bp`, thuis in `hm`, mobiel in `mb`; heeft een contact alleen een werk- of toestelnummer, dan staat
dat in `hm`. De gouden gids (`type=yp`) geeft een lege lijst.

Zonder `type=` wordt het merk herkend aan de User-Agent (Yealink, anders Cisco).

## 4. Import uit Google Contacts

### Google Cloud (eenmalig)
1. Maak op console.cloud.google.com een project en zet de **People API** aan.
2. Stel het **OAuth-toestemmingsscherm** in (External) en voeg je eigen Gmail toe als testgebruiker.
   Zet de app daarna op **In production**. Blijft hij op *Testing*, dan verloopt de token na 7 dagen
   en stopt de import. Google toont dan een waarschuwing "niet geverifieerd". Voor eigen gebruik
   kun je die wegklikken.
3. Maak onder **Credentials** een *OAuth client ID* van het type **Desktop app**,
   download de JSON en zet die neer als `import/client_secret.json`.

### Server
```bash
sudo apt install python3-googleapi python3-google-auth-oauthlib python3-pymysql
sudo mkdir -p /opt/phonebook-import && sudo cp import/* /opt/phonebook-import/
cd /opt/phonebook-import
cp import.ini.example import.ini && chmod 600 import.ini client_secret.json   # wachtwoord invullen
```

Koppelen (de server heeft geen browser, dus via een SSH-tunnel vanaf je laptop):
```bash
ssh -L 8765:localhost:8765 michiel@192.168.0.7
python3 /opt/phonebook-import/google_import.py --auth
# open de getoonde URL op je laptop en geef toestemming -> token.json wordt opgeslagen
```

Proefdraaien en daarna echt importeren:
```bash
python3 google_import.py --dry-run
python3 google_import.py
```

Elk uur synchroniseren (`crontab -e`):
```
7 * * * * /usr/bin/python3 /opt/phonebook-import/google_import.py >> /var/log/phonebook-import.log 2>&1
```

### Wat de import doet
- Alleen contacten met minstens een telefoonnummer.
- Het Google-label wordt de groep. Zonder label komt het contact in `default_group` (Gmail).
- Met `only_labels = Familie, Vrienden` in import.ini komen alleen die labels mee.
- Typen: werk/hoofdnummer naar `office`, mobiel naar `mobile`, thuis/overig naar `other`.
  Extra nummers gaan naar een vrije kolom (max. 3 per contact).
- Nummers worden als `+316...` opgeslagen. phonebook.php maakt daar `06...` van
  (`rewrite` in config.php).
- Is een contact in Google verwijderd, dan krijgt het `active=0` (het blijft in de tabel).
