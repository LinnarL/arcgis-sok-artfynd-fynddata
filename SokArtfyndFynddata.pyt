# -*- coding: utf-8 -*-
"""
SokArtfyndFynddata.pyt

Söker i SLU Artdatabankens Species Observation System (SOS) och skriver
resultatet till en punkt-featureklass. Sökfiltren följer webbapplikationen
Fynddata (https://fynddata.artdatabanken.se), grupperade som i dess flikar:
Taxa, Tid, Geografi, Fyndegenskaper och Dataset.

API      : https://api.artdatabanken.se/species-observation-system/v1
Nyckel   : https://api-portal.artdatabanken.se/ (Ocp-Apim-Subscription-Key)
Filter   : SearchFilterDto i https://github.com/biodiversitydata-se/SOS

Artnamn i taxonrutan slås upp i Dyntaxa Taxon Service
(https://api.artdatabanken.se/taxonservice/v1, GET /taxa/search och
/taxa/{id}/parentids) med samma nyckel; SOS-nyckeln fungerar där.

Endpoints som används (verifierade mot v1 2026-08-25):
    POST /Observations/Count           - antal träffar, för progressorn
    POST /Observations/SearchByCursor  - hämtar alla poster, ?cursor=<nextCursor>
    GET  /Areas?areaTypes=<typ>        - områdesnamn -> featureId
    GET  /TaxonLists                   - artlistornas id
    GET  /DataProviders                - datasetens id

Sökområde: geographics.geometries, en lista med GeoJSON-polygoner i WGS84
({"type": "polygon", "coordinates": [yttre ring, hål ...]}). Hål respekteras
(kontrollerat 2026-10-05: ruta 1 574 träffar, inre ruta 226, ruta med den
inre som hål 1 348).

Begränsningar i det publika API:et:
  - Skyddade (skyddsklassade) fynd kräver personlig inloggning (OAuth). Med enbart
    en API-nyckel returneras det publika urvalet.
  - Fynddatas Artportalen-specifika fyndegenskaper (aktiviteter, ospontan,
    IAS-åtgärder, sök på period över flera år) ligger i SOS interna filter och går
    inte att nå med en API-nyckel. De saknas därför här.
"""

import arcpy
import datetime
import difflib
import json
import os
import re
import shutil
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from xml.sax.saxutils import escape

# =============================================================================
# Konstanter
# =============================================================================

API_BASE = "https://api.artdatabanken.se/species-observation-system/v1"
# Artnamn slås upp här med samma nyckel; SOS-nyckeln gäller också Dyntaxa.
DYNTAXA_API = "https://api.artdatabanken.se/taxonservice/v1"
DYNTAXA_PAGE_SIZE = 100
DYNTAXA_MAX_PAGES = 3
DYNTAXA_MIN_SIMILARITY = 85     # procent, för närmaste träff när namnet inte finns exakt
DYNTAXA_AMBIGUITY_MARGIN = 0.02 # närmaste träff får inte ha ett annat taxon så här nära

TAKE = 1000                 # API:ets maxvärde per anrop
HTTP_RETRIES = 4
HTTP_TIMEOUT = 180

# Miljövariabel som används när parametern API-nyckel lämnas tom. Ett värde
# som skrivs i dialogen sparas i projektets geoprocessing-historik, det gör
# inte en miljövariabel.
API_KEY_ENV = "ARTDATABANKEN_API_KEY"
USER_AGENT = "ArcGIS-Pro-SokIFynddata/1.0"

SWEREF99TM = 3006
WGS84 = 4326

APP_DIR = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
                       "ArcGIS Fynddata")
PRESET_DIR = os.path.join(APP_DIR, "presets")
CACHE_DIR = os.path.join(APP_DIR, "cache")

# --- Avgränsning med polygon eller utbredning --------------------------------
# Geografi är frivillig i det här verktyget, så valet har ett tredje alternativ
# utan polygon eller utbredning. Områdesvalen (län, kommun ...) gäller oavsett.

AOI_NONE = "Ingen polygon eller utbredning"
AOI_POLYGONS = "Polygoner (lager eller ritade i kartan)"
AOI_EXTENT = "Utbredning (kartvy, lager eller koordinater)"
# Äldre etikett som skript kan skicka. Visas inte i listan.
AOI_ALIASES = {"Polygoner i ett lager": AOI_POLYGONS}

# Antal punkter per sida när en utbredning görs om till polygon, så att
# rektangeln behåller sin form efter omprojicering till WGS84.
EXTENT_DENSIFY = 16

# --- Rödlistekategorier ------------------------------------------------------

REDLIST = [
    ("RE", "Nationellt utdöd (RE)"),
    ("CR", "Akut hotad (CR)"),
    ("EN", "Starkt hotad (EN)"),
    ("VU", "Sårbar (VU)"),
    ("NT", "Nära hotad (NT)"),
    ("DD", "Kunskapsbrist (DD)"),
    ("LC", "Livskraftig (LC)"),
    ("NA", "Ej tillämplig (NA)"),
    ("NE", "Ej bedömd (NE)"),
]

# --- Artlistor. Id:n från GET /TaxonLists, kontrollerade 2026-08-25 ----------

TAXON_LISTS = [
    (1,  "Fridlysta arter"),
    (2,  "Signalarter"),
    (4,  "Främmande arter i Sverige"),
    (5,  "EU-förordning 1143/2014, invasiva främmande arter"),
    (42, "Nationell förteckning över invasiva främmande arter"),
    (19, "Risklista - Mycket hög risk (SE)"),
    (20, "Risklista - Hög risk (HI)"),
    (21, "Risklista - Potentiellt hög risk (PH)"),
    (22, "Risklista - Låg risk (LO)"),
    (23, "Risklista - Ingen känd risk (NK)"),
    (9,  "Habitatdirektivets bilaga 2"),
    (10, "Habitatdirektivets bilaga 2 (prioriterad art)"),
    (11, "Habitatdirektivets bilaga 4"),
    (12, "Habitatdirektivets bilaga 5"),
    (15, "Fågeldirektivet - bilaga 1"),
    (16, "Fågeldirektivet - bilaga 2"),
    (14, "Prioriterade fåglar i Skogsvårdslagen"),
    (17, "Åtgärdsprogram"),
    (18, "Skogsstyrelsens naturvårdsarter"),
    (24, "Rödlistade - Nära hotad (NT)"),
    (25, "Rödlistade - Sårbar (VU)"),
    (26, "Rödlistade - Starkt hotad (EN)"),
    (27, "Rödlistade - Akut hotad (CR)"),
    (28, "Rödlistade - Nationellt utdöd (RE)"),
    (29, "Rödlistade - Kunskapsbrist (DD)"),
]

TAXON_LIST_OPERATOR = [
    ("Merge", "Komplettera urvalet (Merge)"),
    ("Filter", "Begränsa urvalet (Filter)"),
]

# --- Dataset. Id:n från GET /DataProviders, kontrollerade 2026-08-25 ---------

PROVIDERS = [
    (1,  "Artportalen"),
    (3,  "Databasen för provfiske vid kusten KUL"),
    (4,  "Miljödata MVM"),
    (5,  "Nationellt Register över Sjöprovfisken NORS"),
    (6,  "Svenskt Elfiskeregister SERS"),
    (7,  "Virtuella Herbariet"),
    (8,  "SHARK Svenskt HavsARKiv"),
    (9,  "Ringmärkningscentralen, via GBIF"),
    (10, "Entomologiska samlingarna (NHRS), via GBIF"),
    (11, "Svenska Malaisefälle projektet (SMTP), via GBIF"),
    (12, "Tumlare Observationsdatabasen, via GBIF"),
    (13, "Svensk Dagfjärilsövervakning, via GBIF"),
    (16, "Riksskogstaxeringen: vegetationsförekomst"),
    (17, "Observationsdatabasen"),
    (18, "Biologg"),
    (19, "iNaturalist Sverige"),
    (20, "Svensk Fågeltaxering: Nationell kustfågelövervakning, via GBIF"),
    (21, "Svensk Fågeltaxering: Sommarpunktrutter, via GBIF"),
    (22, "Svensk Fågeltaxering: Standardrutter, via GBIF"),
    (23, "GDP Häckande Kustfåglar i Bottniska Viken, via GBIF"),
    (24, "Nationell ängs- och betesmarksinventering (TUVA), via GBIF"),
    (25, "Nationella inventeringar av landskapet i Sverige (NILS)"),
    (26, "Samlingar från Göteborgs naturhistoriska museum (GNM), via GBIF"),
    (27, "Lunds universitets biologiska museum - Faunistiska samlingar"),
    (28, "Riksskogstaxeringen: vegetationsförekomst, upphört stickprov"),
    (29, "Kusttrålning"),
]

# Dataset som Fynddata utelämnar i en ny sökning. Uppmätt 2026-10-12: Fynddatas
# server sätter alla dataset utom dessa när sökformuläret rensas, oavsett vad
# klienten skickar. I Uppsala län står de för 24 697 fynd.
DEFAULT_EXCLUDED_PROVIDERS = (18, 28)       # Biologg, Riksskogstaxeringen upphört stickprov

# --- Områdestyper ------------------------------------------------------------

AREA_TYPES = [
    ("County", "Län"),
    ("Municipality", "Kommun"),
    ("Province", "Provins"),
    ("Parish", "Socken"),
    ("WaterArea", "Vattenområde"),
    ("BirdValidationArea", "Fågelområde"),
    ("CountryRegion", "Region"),
    ("ProtectedNature", "Skyddad natur"),
    ("Spa", "Spa"),
    ("Sci", "Sci"),
    ("SwedishForestAgencyDistricts", "Skogsstyrelsens distrikt"),
    ("Ramsar", "Ramsar"),
    ("NatureType", "Naturtyp"),
]

# Områdestyper som är små och stabila nog att ligga inbakade, så att
# områdesväljaren fungerar direkt utan nätanrop i valideringen.
# Övriga typer hämtas av verktyget "Uppdatera referenslistor" och cachas.

COUNTIES = {
    "10": "Blekinge",
    "20": "Dalarna",
    "9": "Gotland",
    "21": "Gävleborg",
    "13": "Halland",
    "23": "Jämtland",
    "6": "Jönköping",
    "8": "Kalmar",
    "7": "Kronoberg",
    "25": "Norrbotten",
    "12": "Skåne",
    "1": "Stockholm",
    "4": "Södermanland",
    "3": "Uppsala",
    "17": "Värmland",
    "24": "Västerbotten",
    "22": "Västernorrland",
    "19": "Västmanland",
    "14": "Västra Götaland",
    "18": "Örebro",
    "5": "Östergötland",
}

PROVINCES = {
    "2": "Blekinge",
    "7": "Bohuslän",
    "31": "Bottenhavet",
    "30": "Bottenviken",
    "16": "Dalarna",
    "8": "Dalsland",
    "5": "Gotland",
    "17": "Gästrikland",
    "6": "Halland",
    "18": "Hälsingland",
    "23": "Härjedalen",
    "24": "Jämtland",
    "33": "Kattegatt",
    "28": "Lule lappmark",
    "26": "Lycksele lappmark",
    "19": "Medelpad",
    "22": "Norrbotten",
    "10": "Närke",
    "27": "Pite lappmark",
    "34": "Skagerrak",
    "1": "Skåne",
    "3": "Småland",
    "12": "Södermanland",
    "29": "Torne lappmark",
    "13": "Uppland",
    "15": "Värmland",
    "21": "Västerbotten",
    "9": "Västergötland",
    "14": "Västmanland",
    "20": "Ångermanland",
    "25": "Åsele lappmark",
    "4": "Öland",
    "11": "Östergötland",
    "32": "Östersjön",
}

MUNICIPALITIES = {
    "1440": "Ale",
    "1489": "Alingsås",
    "764": "Alvesta",
    "604": "Aneby",
    "1984": "Arboga",
    "2506": "Arjeplog",
    "2505": "Arvidsjaur",
    "1784": "Arvika",
    "1882": "Askersund",
    "2084": "Avesta",
    "1460": "Bengtsfors",
    "2326": "Berg",
    "2403": "Bjurholm",
    "1260": "Bjuv",
    "2582": "Boden",
    "1443": "Bollebygd",
    "2183": "Bollnäs",
    "885": "Borgholm",
    "2081": "Borlänge",
    "1490": "Borås",
    "127": "Botkyrka",
    "560": "Boxholm",
    "1272": "Bromölla",
    "2305": "Bräcke",
    "1231": "Burlöv",
    "1278": "Båstad",
    "1438": "Dals-Ed",
    "162": "Danderyd",
    "1862": "Degerfors",
    "2425": "Dorotea",
    "1730": "Eda",
    "125": "Ekerö",
    "686": "Eksjö",
    "862": "Emmaboda",
    "381": "Enköping",
    "484": "Eskilstuna",
    "1285": "Eslöv",
    "1445": "Essunga",
    "1982": "Fagersta",
    "1382": "Falkenberg",
    "1499": "Falköping",
    "2080": "Falun",
    "1782": "Filipstad",
    "562": "Finspång",
    "482": "Flen",
    "1763": "Forshaga",
    "1439": "Färgelanda",
    "2026": "Gagnef",
    "662": "Gislaved",
    "461": "Gnesta",
    "617": "Gnosjö",
    "980": "Gotland",
    "1764": "Grums",
    "1444": "Grästorp",
    "1447": "Gullspång",
    "2523": "Gällivare",
    "2180": "Gävle",
    "1480": "Göteborg",
    "1471": "Götene",
    "643": "Habo",
    "1783": "Hagfors",
    "1861": "Hallsberg",
    "1961": "Hallstahammar",
    "1380": "Halmstad",
    "1761": "Hammarö",
    "136": "Haninge",
    "2583": "Haparanda",
    "331": "Heby",
    "2083": "Hedemora",
    "1283": "Helsingborg",
    "1466": "Herrljunga",
    "1497": "Hjo",
    "2104": "Hofors",
    "126": "Huddinge",
    "2184": "Hudiksvall",
    "860": "Hultsfred",
    "1315": "Hylte",
    "1863": "Hällefors",
    "2361": "Härjedalen",
    "2280": "Härnösand",
    "1401": "Härryda",
    "1293": "Hässleholm",
    "305": "Håbo",
    "1284": "Höganäs",
    "821": "Högsby",
    "1266": "Hörby",
    "1267": "Höör",
    "2510": "Jokkmokk",
    "123": "Järfälla",
    "680": "Jönköping",
    "2514": "Kalix",
    "880": "Kalmar",
    "1446": "Karlsborg",
    "1082": "Karlshamn",
    "1883": "Karlskoga",
    "1080": "Karlskrona",
    "1780": "Karlstad",
    "483": "Katrineholm",
    "1715": "Kil",
    "513": "Kinda",
    "2584": "Kiruna",
    "1276": "Klippan",
    "330": "Knivsta",
    "2282": "Kramfors",
    "1290": "Kristianstad",
    "1781": "Kristinehamn",
    "2309": "Krokom",
    "1881": "Kumla",
    "1384": "Kungsbacka",
    "1960": "Kungsör",
    "1482": "Kungälv",
    "1261": "Kävlinge",
    "1983": "Köping",
    "1381": "Laholm",
    "1282": "Landskrona",
    "1860": "Laxå",
    "1814": "Lekeberg",
    "2029": "Leksand",
    "1441": "Lerum",
    "761": "Lessebo",
    "186": "Lidingö",
    "1494": "Lidköping",
    "1462": "Lilla Edet",
    "1885": "Lindesberg",
    "580": "Linköping",
    "781": "Ljungby",
    "2161": "Ljusdal",
    "1864": "Ljusnarsberg",
    "1262": "Lomma",
    "2085": "Ludvika",
    "2580": "Luleå",
    "1281": "Lund",
    "2481": "Lycksele",
    "1484": "Lysekil",
    "1280": "Malmö",
    "2023": "Malung-Sälen",
    "2418": "Malå",
    "1493": "Mariestad",
    "1463": "Mark",
    "767": "Markaryd",
    "1461": "Mellerud",
    "586": "Mjölby",
    "2062": "Mora",
    "583": "Motala",
    "642": "Mullsjö",
    "1430": "Munkedal",
    "1762": "Munkfors",
    "1481": "Mölndal",
    "861": "Mönsterås",
    "840": "Mörbylånga",
    "182": "Nacka",
    "1884": "Nora",
    "1962": "Norberg",
    "2132": "Nordanstig",
    "2401": "Nordmaling",
    "581": "Norrköping",
    "188": "Norrtälje",
    "2417": "Norsjö",
    "881": "Nybro",
    "140": "Nykvarn",
    "480": "Nyköping",
    "192": "Nynäshamn",
    "682": "Nässjö",
    "2101": "Ockelbo",
    "1060": "Olofström",
    "2034": "Orsa",
    "1421": "Orust",
    "1273": "Osby",
    "882": "Oskarshamn",
    "2121": "Ovanåker",
    "481": "Oxelösund",
    "2521": "Pajala",
    "1402": "Partille",
    "1275": "Perstorp",
    "2581": "Piteå",
    "2303": "Ragunda",
    "2409": "Robertsfors",
    "1081": "Ronneby",
    "2031": "Rättvik",
    "1981": "Sala",
    "128": "Salem",
    "2181": "Sandviken",
    "191": "Sigtuna",
    "1291": "Simrishamn",
    "1265": "Sjöbo",
    "1495": "Skara",
    "2482": "Skellefteå",
    "1904": "Skinnskatteberg",
    "1264": "Skurup",
    "1496": "Skövde",
    "2061": "Smedjebacken",
    "2283": "Sollefteå",
    "163": "Sollentuna",
    "184": "Solna",
    "2422": "Sorsele",
    "1427": "Sotenäs",
    "1230": "Staffanstorp",
    "1415": "Stenungsund",
    "180": "Stockholm",
    "1760": "Storfors",
    "2421": "Storuman",
    "486": "Strängnäs",
    "1486": "Strömstad",
    "2313": "Strömsund",
    "183": "Sundbyberg",
    "2281": "Sundsvall",
    "1766": "Sunne",
    "1907": "Surahammar",
    "1214": "Svalöv",
    "1263": "Svedala",
    "1465": "Svenljunga",
    "1785": "Säffle",
    "2082": "Säter",
    "684": "Sävsjö",
    "2182": "Söderhamn",
    "582": "Söderköping",
    "181": "Södertälje",
    "1083": "Sölvesborg",
    "1435": "Tanum",
    "1472": "Tibro",
    "1498": "Tidaholm",
    "360": "Tierp",
    "2262": "Timrå",
    "763": "Tingsryd",
    "1419": "Tjörn",
    "1270": "Tomelilla",
    "1737": "Torsby",
    "834": "Torsås",
    "1452": "Tranemo",
    "687": "Tranås",
    "1287": "Trelleborg",
    "1488": "Trollhättan",
    "488": "Trosa",
    "138": "Tyresö",
    "160": "Täby",
    "1473": "Töreboda",
    "1485": "Uddevalla",
    "1491": "Ulricehamn",
    "2480": "Umeå",
    "114": "Upplands Väsby",
    "139": "Upplands-Bro",
    "380": "Uppsala",
    "760": "Uppvidinge",
    "584": "Vadstena",
    "665": "Vaggeryd",
    "563": "Valdemarsvik",
    "115": "Vallentuna",
    "2021": "Vansbro",
    "1470": "Vara",
    "1383": "Varberg",
    "187": "Vaxholm",
    "1233": "Vellinge",
    "685": "Vetlanda",
    "2462": "Vilhelmina",
    "884": "Vimmerby",
    "2404": "Vindeln",
    "428": "Vingåker",
    "1487": "Vänersborg",
    "2460": "Vännäs",
    "120": "Värmdö",
    "683": "Värnamo",
    "883": "Västervik",
    "1980": "Västerås",
    "780": "Växjö",
    "1442": "Vårgårda",
    "512": "Ydre",
    "1286": "Ystad",
    "765": "Älmhult",
    "2039": "Älvdalen",
    "319": "Älvkarleby",
    "2560": "Älvsbyn",
    "1292": "Ängelholm",
    "1492": "Åmål",
    "2260": "Ånge",
    "2321": "Åre",
    "1765": "Årjäng",
    "2463": "Åsele",
    "1277": "Åstorp",
    "561": "Åtvidaberg",
    "1407": "Öckerö",
    "509": "Ödeshög",
    "1880": "Örebro",
    "1257": "Örkelljunga",
    "2284": "Örnsköldsvik",
    "2380": "Östersund",
    "117": "Österåker",
    "382": "Östhammar",
    "1256": "Östra Göinge",
    "2513": "Överkalix",
    "2518": "Övertorneå",
}

BUILTIN_AREAS = {
    "County": COUNTIES,
    "Province": PROVINCES,
    "Municipality": MUNICIPALITIES,
}

# --- Val i dialogen ----------------------------------------------------------

DATE_PRESETS = [
    "Alla år",
    "Innevarande år",
    "Föregående år",
    "Senaste 5 åren",
    "Senaste 25 åren",
    "Anpassat",
]

DATE_FILTER_TYPES = [
    ("OverlappingStartDateAndEndDate", "Fyndet överlappar perioden (inkludera periodfynd)"),
    ("BetweenStartDateAndEndDate", "Fyndet ligger helt inom perioden"),
    ("OnlyStartDate", "Endast startdatum inom perioden"),
    ("OnlyEndDate", "Endast slutdatum inom perioden"),
]

TIME_RANGES = [
    ("Morning", "Morgon"),
    ("Forenoon", "Förmiddag"),
    ("Afternoon", "Eftermiddag"),
    ("Evening", "Kväll"),
]

OCCURRENCE_STATUS = [
    ("present", "Endast observerad"),
    ("absent", "Endast ej observerad"),
    ("BothPresentAndAbsent", "Både observerad och ej observerad"),
]

NOT_RECOVERED = [
    ("NoFilter", "Ingen filtrering"),
    ("DontIncludeNotRecovered", "Uteslut ej återfunna"),
    ("OnlyNotRecovered", "Endast ej återfunna"),
    ("IncludeNotRecovered", "Inkludera ej återfunna"),
]

DETERMINATION = [
    ("NoFilter", "Ingen filtrering"),
    ("NotUnsureDetermination", "Endast säker artbestämning"),
    ("OnlyUnsureDetermination", "Endast osäker artbestämning"),
]

VERIFICATION = [
    ("BothVerifiedAndNotVerified", "Ingen filtrering"),
    ("Verified", "Endast verifierade"),
    ("NotVerified", "Endast ej verifierade"),
]

BIRD_NEST = [
    (1,  "bo, ägg/ungar"),
    (2,  "bo, hörda ungar"),
    (3,  "misslyckad häckning"),
    (4,  "ruvande"),
    (5,  "äggskal"),
    (6,  "föda åt ungar"),
    (7,  "bär exkrementsäck"),
    (8,  "besöker bebott bo"),
    (9,  "pulli/nyligen flygga ungar"),
    (10, "nyligen använt bo"),
    (11, "avledningsbeteende"),
    (12, "bobygge"),
    (13, "ruvfläckar"),
    (14, "upprörd, varnande"),
    (15, "bobesök?"),
    (16, "parning/parningsceremonier"),
    (17, "permanent revir"),
    (18, "par i lämplig häckbiotop"),
    (19, "spel/sång"),
    (20, "obs i häcktid, lämplig biotop"),
]

# =============================================================================
# Fältkarta
# =============================================================================
# (json_path, fältnamn, typ, längd, alias)
# Sökvägarna är kontrollerade mot 1000 riktiga poster från flera dataset
# 2026-08-25. API:et utelämnar tomma fält, så att ett fält som saknas på en post
# betyder att posten inte har värdet, inte att sökvägen är fel.

FIELD_MAP = [
    ("occurrence.occurrenceId", "occurrence_id", "TEXT", 255, "Observation GUID"),
    ("occurrence.occurrenceStatus.value", "patraffad", "TEXT", 50, "Påträffad"),
    ("taxon.id", "taxonid", "LONG", None, "Taxon ID"),
    ("taxon.scientificName", "vetnamn", "TEXT", 255, "Vetenskapligt namn"),
    ("taxon.vernacularName", "svenamn", "TEXT", 255, "Svenskt namn"),
    ("taxon.attributes.taxonCategory.value", "taxkat", "TEXT", 50, "Taxonkategori"),
    ("taxon.attributes.organismGroup", "organismgrp", "TEXT", 100, "Organismgrupp"),
    ("taxon.attributes.redlistCategory", "redcat", "TEXT", 20, "Rödlistekategori"),
    ("occurrence.sensitivityCategory", "skyddsklass", "LONG", None, "Fyndets skyddsklass"),
    ("event.startDate", "startdat", "DATE", None, "Startdatum"),
    ("event.endDate", "slutdat", "DATE", None, "Slutdatum"),
    ("event.plainStartTime", "starttid", "TEXT", 20, "Starttid"),
    ("event.plainEndTime", "sluttid", "TEXT", 20, "Sluttid"),
    ("location.sweref99TmX", "swe99_x", "LONG", None, "SWEREF99TM X (öst)"),
    ("location.sweref99TmY", "swe99_y", "LONG", None, "SWEREF99TM Y (nord)"),
    ("location.decimalLongitude", "wgs84_lon", "DOUBLE", None, "Longitud (WGS84)"),
    ("location.decimalLatitude", "wgs84_lat", "DOUBLE", None, "Latitud (WGS84)"),
    ("location.coordinateUncertaintyInMeters", "noggrann", "LONG", None, "Koordinatnoggrannhet (m)"),
    ("location.locality", "lokal", "TEXT", 500, "Lokal"),
    ("location.locationRemarks", "lokalkom", "TEXT", 1000, "Lokalkommentar"),
    ("location.county.name", "lan", "TEXT", 100, "Län"),
    ("location.municipality.name", "kommun", "TEXT", 100, "Kommun"),
    ("location.province.name", "provins", "TEXT", 100, "Provins"),
    ("location.parish.name", "socken", "TEXT", 100, "Socken"),
    ("occurrence.recordedBy", "observator", "TEXT", 500, "Observatör"),
    ("occurrence.reportedBy", "rapportor", "TEXT", 500, "Rapportör"),
    ("occurrence.individualCount", "antind", "TEXT", 100, "Antal individer"),
    ("occurrence.organismQuantity", "kvantitet", "TEXT", 100, "Organismkvantitet"),
    ("occurrence.organismQuantityUnit.value", "kvantenhet", "TEXT", 100, "Organismkvantitetsenhet"),
    ("occurrence.lifeStage.value", "stadium", "TEXT", 100, "Stadium/ålder"),
    ("occurrence.sex.value", "kon", "TEXT", 50, "Kön"),
    ("occurrence.activity.value", "aktivitet", "TEXT", 100, "Aktivitet"),
    ("occurrence.behavior.value", "beteende", "TEXT", 100, "Beteende"),
    ("occurrence.occurrenceRemarks", "kommentar", "TEXT", 2000, "Kommentar"),
    ("identification.verificationStatus.value", "verstat", "TEXT", 100, "Verifieringsstatus"),
    ("identification.uncertainIdentification", "osaker_best", "TEXT", 10, "Osäker artbestämning"),
    ("occurrence.isNeverFoundObservation", "ald_funnen", "TEXT", 10, "Aldrig funnen"),
    ("occurrence.isNotRediscoveredObservation", "ej_aterfunnen", "TEXT", 10, "Ej återfunnen"),
    ("occurrence.isNaturalOccurrence", "spontan", "TEXT", 10, "Spontan"),
    ("datasetName", "dataset", "TEXT", 255, "Dataset"),
    ("event.habitat", "habitat", "TEXT", 2000, "Habitat"),
    ("occurrence.biotope.value", "biotop", "TEXT", 255, "Biotop"),
    ("occurrence.substrate.description", "substrat", "TEXT", 1000, "Substrat"),
    ("taxon.attributes.protectedByLaw", "fridlyst", "TEXT", 10, "Fridlyst"),
    ("taxon.attributes.actionPlan", "agp", "TEXT", 100, "Åtgärdsprogram"),
    ("taxon.birdDirectiveAnnex1", "fagdir_b1", "TEXT", 10, "Fågeldirektivet bilaga 1"),
    ("taxon.attributes.natura2000HabitatsDirectiveArticle2", "habdir_b2", "TEXT", 10, "Habitatdirektivet bilaga 2"),
    ("taxon.attributes.natura2000HabitatsDirectiveArticle4", "habdir_b4", "TEXT", 10, "Habitatdirektivet bilaga 4"),
    ("taxon.attributes.natura2000HabitatsDirectiveArticle5", "habdir_b5", "TEXT", 10, "Habitatdirektivet bilaga 5"),
    ("taxon.attributes.isInvasiveInSweden", "frammande", "TEXT", 10, "Främmande i Sverige"),
    ("occurrence.catalogNumber", "urs_id", "TEXT", 255, "Ursprungskällans observations-id"),
    ("occurrence.reportedDate", "rapdat", "DATE", None, "Rapporterad (datum)"),
    ("modified", "andrad", "DATE", None, "Ändrad"),
    ("ownerInstitutionCode", "dataagare", "TEXT", 255, "Dataägare"),
    ("projectsSummary.project1Name", "projekt", "TEXT", 255, "Projekt"),
    ("occurrence.url", "url", "TEXT", 500, "Länk"),
    ("isGeneralized", "diffuserad", "TEXT", 10, "Diffuserad"),
]

# =============================================================================
# Verktygstips
# =============================================================================
# Visas i verktygsdialogen. arcpy.Parameter har inget attribut för detta; Pro
# läser texten ur <verktygslåda>.<verktyg>.pyt.xml, som _write_tool_metadata
# skriver från den här tabellen. Nyckel: verktygsklassens namn, parameternamn.

_KEY_TIP = (
    "Prenumerationsnyckel till Species Observation System, skickas som "
    "Ocp-Apim-Subscription-Key. Hämtas gratis på api-portal.artdatabanken.se. "
    "Lämna tomt för att använda miljövariabeln " + API_KEY_ENV + ", vilket är "
    "att föredra: en nyckel som skrivs här sparas i projektets geoprocessing-"
    "historik. Nyckeln ger det publika urvalet; skyddade fynd kräver personlig "
    "inloggning och kommer inte med."
)

TOOLTIPS = {
    "SokIFynddata": {
        "out_fc": (
            "Punkt-featureklass som skapas, en punkt per fynd med 57 attributfält. "
            "Finns den redan skrivs den över. Om sökningen ger noll träffar skapas "
            "ingen featureklass."
        ),
        "api_key": _KEY_TIP + " Sparas aldrig i en förinställning.",
        "preset": (
            "Läser in en sparad förinställning och fyller i sökparametrarna. Värden "
            "du ändrar efteråt behålls. Förinställningarna ligger som JSON-filer i "
            "%LOCALAPPDATA%\\ArcGIS Fynddata\\presets."
        ),
        "save_preset": (
            "Namn att spara de aktuella sökparametrarna under när verktyget körs. "
            "En förinställning med samma namn skrivs över. Utdata, API-nyckel och "
            "polygoner (lager eller ritade) sparas inte; en utbredning gör det."
        ),
        "delete_preset": (
            "Tar bort den förinställning som är vald ovan när verktyget körs. "
            "Sökningen körs ändå."
        ),
        "taxon_ids": (
            "Taxa som ska sökas, som artnamn eller Dyntaxa-id, gärna blandat: till "
            "exempel utter, Lutra lutra eller 100077. Avgränsa med komma, semikolon "
            "eller radbrytning (en kolumn från Excel går att klistra in). Svenska och "
            "vetenskapliga namn och synonymer fungerar, med eller utan auktor; namn på "
            "sp. ger släktet. Namnen slås upp i Dyntaxa när verktyget körs och varje "
            "träff skrivs i loggen. Stavas ett namn fel används närmaste träff om den "
            "är minst 85 % lik och ingen annan är lika nära, med en varning. Ett namn "
            "som inte kan matchas stoppar körningen. Tomt betyder alla taxa."
        ),
        "include_underlying": (
            "Ta med alla taxa under de angivna, till exempel alla arter i ett släkte. "
            "Förvalt är ja. Gäller bara när taxa är angivna."
        ),
        "only_species": (
            "Ta bara med fynd bestämda till art. Fynd bestämda till släkte, "
            "underart eller hybrid utesluts."
        ),
        "redlist_categories": (
            "Ta bara med taxa i de valda kategorierna i den aktuella rödlistan. "
            "Tomt betyder ingen begränsning."
        ),
        "taxon_lists": (
            "Artlistor från Artdatabanken, till exempel fridlysta arter, signalarter "
            "och direktivens bilagor. Hur de kombineras med övriga taxonval styrs av "
            "Artlistornas roll."
        ),
        "taxon_list_operator": (
            "Komplettera (Merge) lägger artlistornas taxa till de angivna taxa. "
            "Begränsa (Filter) behåller bara de angivna taxa som också finns på "
            "någon av listorna."
        ),
        "only_invasive": "Ta bara med taxa som räknas som främmande i Sverige.",
        "date_preset": (
            "Observationsdatum. Senaste 5 och 25 åren räknas från 1 januari, så att "
            "hela år kommer med. Anpassat aktiverar Från och Till."
        ),
        "start_date": "Periodens första dag. Används bara när tidsperioden är Anpassat.",
        "end_date": "Periodens sista dag. Används bara när tidsperioden är Anpassat.",
        "date_filter_type": (
            "Hur fyndets start- och slutdatum jämförs med perioden. Förvalt är att "
            "fyndet ska ligga helt inom perioden, som i Fynddata. Överlappar "
            "motsvarar Inkludera periodfynd i Fynddata och tar också med fynd som "
            "sträcker sig över periodgränsen, till exempel en fälla som stått ute "
            "i flera veckor."
        ),
        "time_ranges": "Ta bara med fynd gjorda under de valda delarna av dygnet.",
        "modified_from": (
            "Ta bara med fynd som registrerats eller ändrats detta datum eller "
            "senare. Användbart för att hämta det som tillkommit sedan förra sökningen."
        ),
        "modified_to": "Ta bara med fynd som registrerats eller ändrats senast detta datum.",
        "aoi_mode": (
            "Hur sökningen avgränsas geografiskt, utöver eventuella områden nedan. "
            "'Ingen polygon eller utbredning' söker i hela Sverige, eller bara i de "
            "valda områdena. 'Polygoner' söker inom polygoner i ett lager eller som "
            "du ritar i kartan. 'Utbredning' söker inom en rektangel: kartvyns "
            "aktuella utbredning, ett lagers utbredning, en ritad rektangel eller "
            "inskrivna koordinater."
        ),
        "aoi": (
            "Polygoner som avgränsar sökningen. Välj ett polygonlager i listan, eller "
            "rita polygoner i kartan med pennan. Har lagret ett urval används bara de "
            "valda polygonerna. Lagret måste ha ett koordinatsystem. Stora eller "
            "detaljerade polygoner gör anropet större; förenkla dem om sökningen blir "
            "långsam. Används bara när avgränsningen är Polygoner."
        ),
        "aoi_extent": (
            "Rektangel som avgränsar sökningen. I listan finns kartvyns aktuella "
            "utbredning och varje lagers utbredning; du kan också rita en rektangel "
            "eller skriva in koordinater. Inskrivna koordinater tolkas i den aktiva "
            "kartans koordinatsystem, eller SWEREF 99 TM om ingen karta är öppen. "
            "Vilket som användes står i meddelandena. Används bara när avgränsningen "
            "är Utbredning."
        ),
        "area_type": (
            "Typ av administrativt eller annat namngivet område. Län, kommun och "
            "provins finns inbyggda. Övriga typer måste först hämtas med verktyget "
            "Uppdatera referenslistor."
        ),
        "area_names": (
            "Ett eller flera områden av vald typ. Namn som finns flera gånger visas "
            "med sitt id inom parentes. Kombineras med polygon eller utbredning: då "
            "krävs att fyndet ligger i båda."
        ),
        "consider_accuracy": (
            "Ta också med fynd vars osäkerhetsradie når in i sökområdet, fast själva "
            "koordinaten ligger utanför. Ger fler träffar längs kanterna."
        ),
        "outside_sweden": (
            "Ta med fynd utanför Sverige, till exempel till havs eller över gränsen "
            "i ett ritat område. Förvalt är ja, som i Fynddata. Utan kryss tas bara "
            "fynd i Sverige med."
        ),
        "max_accuracy": (
            "Uteslut fynd med sämre koordinatnoggrannhet än detta, i meter. "
            "Tomt betyder ingen gräns."
        ),
        "occurrence_status": (
            "Förvalt är endast observerade fynd. Ej observerad betyder att arten "
            "eftersöktes men inte hittades."
        ),
        "not_recovered": (
            "Ej återfunna är fynd där arten eftersöktes på en tidigare känd lokal "
            "utan att hittas igen."
        ),
        "determination": (
            "Filtrera på om rapportören angav artbestämningen som osäker. Förvalt "
            "är endast säker artbestämning, som i Fynddata. Ingen filtrering "
            "motsvarar Inkludera osäker artbestämning."
        ),
        "verification": "Filtrera på om fyndet har granskats och verifierats av en expert.",
        "bird_nest": (
            "Bara för fåglar i Artportalen. Tar med fynd med valt häckningskriterium "
            "och alla säkrare kriterier."
        ),
        "providers": (
            "De dataset som ska sökas. Förvalt är samma urval som i Fynddata: alla "
            "utom Biologg och Riksskogstaxeringen, upphört stickprov. Tomt betyder "
            "alla dataset. Artportalen är den överlägset största källan."
        ),
        "out_sr": (
            "Koordinatsystem för utdata. Förvalt och tomt ger SWEREF 99 TM. Punkterna "
            "byggs från fyndets WGS84-koordinat och projiceras hit."
        ),
        "max_records": (
            "Största antal poster att hämta. Tomt hämtar alla träffar. Hämtningen "
            "sker 1 000 poster per anrop, så hundratusentals poster tar flera minuter "
            "och mycket minne."
        ),
    },
    "UppdateraReferenslistor": {
        "api_key": _KEY_TIP,
        "area_types": (
            "Områdestyper vars namnlistor hämtas och sparas i "
            "%LOCALAPPDATA%\\ArcGIS Fynddata\\cache. Befintliga listor skrivs över. "
            "Skyddad natur och naturtyp är flera tusen poster och tar längre tid."
        ),
    },
}


# =============================================================================
# Småhjälpare
# =============================================================================

def _labels(pairs):
    """Etiketterna ur en lista med (kod, etikett)."""
    return [label for _, label in pairs]


def _label_for(pairs, code):
    """Etiketten för en kod."""
    for value, text in pairs:
        if value == code:
            return text
    raise KeyError(code)


def _code_for(pairs, label):
    """Koden bakom en etikett. None om etiketten inte finns."""
    for code, text in pairs:
        if text == label:
            return code
    return None


def _codes_for(pairs, labels):
    if not labels:
        return []
    out = []
    for label in labels:
        code = _code_for(pairs, label)
        if code is not None:
            out.append(code)
    return out


def _get_nested(obj, path):
    """Hämta ett värde ur en nästlad dict med punktnotation."""
    cur = obj
    for key in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
        if cur is None:
            return None
    return cur


def _multi_values(parameter):
    """Värdena ur en multiValue-parameter som en lista med strängar."""
    if parameter.value is None:
        return []
    try:
        return [str(v) for v in parameter.valueAsText.split(";") if v]
    except AttributeError:
        return []


def _clean_multi(parameter):
    """Som _multi_values men tar bort citattecken som Pro lägger på värden
    med blanksteg i."""
    out = []
    for value in _multi_values(parameter):
        value = value.strip()
        if len(value) > 1 and value[0] == "'" and value[-1] == "'":
            value = value[1:-1]
        out.append(value)
    return out


def _parse_date(value):
    """GPDate ger ett datetime. Returnera ISO-datum eller None."""
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        return value.date().isoformat()
    if isinstance(value, datetime.date):
        return value.isoformat()
    text = str(value).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d", "%d/%m/%Y"):
        try:
            return datetime.datetime.strptime(text[:19], fmt).date().isoformat()
        except ValueError:
            continue
    return text[:10]


def _to_datetime(value):
    """ISO-sträng från API:et till datetime, eller None."""
    if not value:
        return None
    text = str(value)
    # "2020-10-14T19:35:25+02:00" -> släpp tidszonen, arcpy vill ha naiv tid
    text = text.replace("Z", "")
    if "+" in text[10:]:
        text = text[:10] + text[10:].split("+")[0]
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(text[:26], fmt)
        except ValueError:
            continue
    return None


def _spatial_reference(parameter):
    """GPCoordinateSystem ger WKT2, som arcpy.SpatialReference(text) inte klarar.
    loadFromString läser både WKT2 och gammal WKT."""
    if parameter is None or not parameter.valueAsText:
        return arcpy.SpatialReference(SWEREF99TM)
    text = parameter.valueAsText
    sr = arcpy.SpatialReference()
    try:
        sr.loadFromString(text)
    except Exception:
        try:
            sr = arcpy.SpatialReference(text)
        except Exception:
            raise ValueError(
                "Kunde inte tolka det valda koordinatsystemet. "
                "Välj ett annat system eller lämna fältet tomt för SWEREF99TM."
            )
    if not (sr.factoryCode or sr.exportToString()):
        raise ValueError("Det valda koordinatsystemet saknar definition.")
    return sr


def _log(messages, text):
    if messages is not None:
        messages.addMessage(text)
    else:
        print(text)


def _warn(messages, text):
    if messages is not None:
        messages.addWarningMessage(text)
    else:
        print("VARNING: " + text)


# =============================================================================
# HTTP
# =============================================================================

def _api_key(parameter):
    """Nyckeln ur parametern, annars ur miljövariabeln. Tom sträng om ingen finns."""
    value = (parameter.valueAsText or "").strip()
    return value or os.environ.get(API_KEY_ENV, "").strip()


def _check_api_key(parameter):
    """Felmeddelande i dialogen när varken parameter eller miljövariabel har en nyckel.
    Miljövariabeln läses när ArcGIS Pro startar, så Pro måste startas om efter setx."""
    if not _api_key(parameter):
        parameter.setErrorMessage(
            "Ange en API-nyckel, eller sätt miljövariabeln {} och starta om "
            "ArcGIS Pro.".format(API_KEY_ENV))


def _headers(api_key):
    return {
        "Ocp-Apim-Subscription-Key": api_key,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }


def _request(url, api_key, body=None, timeout=HTTP_TIMEOUT, what="SOS API"):
    """GET om body är None, annars POST. Gör om vid tillfälliga fel."""
    data = None if body is None else json.dumps(body).encode("utf-8")
    last = None

    for attempt in range(HTTP_RETRIES):
        request = urllib.request.Request(url, data=data, headers=_headers(api_key))
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            # HTTPError ärver både URLError och OSError, så den måste fångas först.
            if exc.code in (408, 429) or exc.code >= 500:
                last = exc
            else:
                raise ValueError(_http_message(exc))
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc

        if attempt < HTTP_RETRIES - 1:
            time.sleep(2 ** attempt)

    raise ValueError(
        "Anropet till {} misslyckades efter {} försök: {}".format(what, HTTP_RETRIES, last)
    )


def _http_message(exc):
    """Läsbart svenskt felmeddelande ur ett HTTPError."""
    try:
        body = exc.read().decode("utf-8")[:400]
    except Exception:
        body = ""

    if exc.code == 401:
        return ("API-nyckeln avvisades (401). Kontrollera nyckeln på "
                "https://api-portal.artdatabanken.se/")
    if exc.code == 403:
        return ("API-nyckeln saknar behörighet för anropet (403). "
                "Skyddade fynd kräver personlig inloggning och går inte att "
                "hämta med enbart en API-nyckel.")
    if exc.code == 404:
        return "Ändpunkten hittades inte (404). API:et kan ha ändrats: {}".format(exc.url)
    return "SOS API svarade {} {}. {}".format(exc.code, exc.reason, body)


# =============================================================================
# Hjälpfunktioner: artnamn till taxon-id via Dyntaxa
# =============================================================================
# Samma regler som i Flagga arter från Dyntaxa. Namnet jämförs utan hänsyn till
# versaler med alla namn (svenska, vetenskapliga, synonymer) på accepterade taxa;
# finns inget exakt namn används närmaste träff, rankad med difflib.

_AUTHOR = re.compile(r"^([A-Z][a-z-]+ [a-z-]+)( [A-Z(].*| \w+\.)$")
_ID_TOKEN = re.compile(r"^\d+(?:\s+\d+)*$")


class NoMatch(Exception):
    """Ett namn som inte kan matchas."""


def _clean_name(name):
    """Namnet utan cf., frågetecken, avslutande sp./spp. och auktor."""
    s = re.sub(r"\b(?:cf|aff)\.", " ", str(name), flags=re.I).replace("?", " ")
    s = re.sub(r"\s+spp?\.?$", "", " ".join(s.split()), flags=re.I)
    return _AUTHOR.sub(r"\1", s).strip()


def _fold(text):
    return text.strip().lower().replace("é", "e").replace("×", "x")


def _recommended(t, category):
    return next((n["name"] for n in t["names"]
                 if n["category"]["value"] == category and n["isRecommended"]), "")


def _taxon_label(t):
    vet, sv = _recommended(t, "ScientificName"), _recommended(t, "SwedishName")
    return "{} ({})".format(vet, sv) if vet and sv else (vet or sv or str(t["taxonId"]))


class Dyntaxa:
    """Slår upp artnamn i Dyntaxa. SOS-nyckeln fungerar också mot Dyntaxa."""

    def __init__(self, api_key):
        self.api_key = api_key
        self.min_similarity = DYNTAXA_MIN_SIMILARITY / 100.0
        self._search_memo = {}
        self._parents_memo = {}

    def _search(self, text, page=1):
        k = (text, page)
        if k not in self._search_memo:
            url = DYNTAXA_API + "/taxa/search?" + urllib.parse.urlencode({
                "searchString": text, "searchFields": "Both",
                "pageSize": DYNTAXA_PAGE_SIZE, "page": page})
            self._search_memo[k] = _request(url, self.api_key, timeout=60, what="Dyntaxa")
        return self._search_memo[k]

    def _parents(self, taxon_id):
        if taxon_id not in self._parents_memo:
            d = _request("{}/taxa/{}/parentids".format(DYNTAXA_API, taxon_id),
                         self.api_key, timeout=60, what="Dyntaxa")
            self._parents_memo[taxon_id] = set(d["taxonIds"])
        return self._parents_memo[taxon_id]

    def _exact(self, text):
        """Accepterade taxa som har exakt detta namn."""
        key = _fold(text)
        hits = {}
        for page in range(1, DYNTAXA_MAX_PAGES + 1):
            d = self._search(text, page)
            for t in d["data"]:
                if t["status"]["value"] == "Accepted" and any(
                        _fold(n["name"]) == key for n in t["names"]):
                    hits[t["taxonId"]] = t
            if hits or page >= d["totalNrOfPages"]:
                break
        return list(hits.values())

    def _species_over_subspecies(self, taxa):
        """Arten när alla taxa är arten och dess underarter eller varieteter, annars None."""
        species = [t for t in taxa if t["category"]["value"] == "Species"]
        if len(species) == 1:
            sid = species[0]["taxonId"]
            if all(t["taxonId"] == sid or sid in self._parents(t["taxonId"]) for t in taxa):
                return species[0]
        return None

    def _nearest(self, text):
        """(taxon, matchat namn, likhet) eller NoMatch med orsaken."""
        q = _fold(text)
        best = {}
        ranked = []
        tried = set()
        for k in (max(4, len(q) // 2), max(4, len(q) // 3)):
            if k >= len(q):
                continue
            for frag in (text[:k], text[-k:]):
                if frag in tried:
                    continue
                tried.add(frag)
                for t in self._search(frag)["data"]:
                    if t["status"]["value"] != "Accepted":
                        continue
                    for n in t["names"]:
                        if n["category"]["value"] not in ("SwedishName", "ScientificName"):
                            continue
                        r = difflib.SequenceMatcher(None, q, _fold(n["name"])).ratio()
                        if r > best.get(t["taxonId"], (0,))[0]:
                            best[t["taxonId"]] = (r, t, n["name"])
            ranked = sorted(best.values(), key=lambda x: -x[0])
            if ranked and ranked[0][0] >= self.min_similarity:
                break
        if not ranked or ranked[0][0] < self.min_similarity:
            raise NoMatch("ingen träff i Dyntaxa" + (
                " (närmast: {} {:.0f} %)".format(ranked[0][2], ranked[0][0] * 100)
                if ranked else ""))
        r, t, name = ranked[0]
        tied = [x[1] for x in ranked if r - x[0] < DYNTAXA_AMBIGUITY_MARGIN]
        if len(tied) > 1:
            t = self._species_over_subspecies(tied)
            if t is None:
                raise NoMatch("flera taxa är lika nära: " + " och ".join(
                    _taxon_label(x) for x in tied[:3]))
        return t, name, r

    def resolve(self, name):
        """(taxonId, etikett, likhet) för ett namn; likhet 1.0 vid exakt träff.
        NoMatch med orsaken när namnet inte kan matchas säkert."""
        text = _clean_name(name)
        if not text:
            raise NoMatch("namnet är tomt efter rensning")
        hits = self._exact(text)
        if len(hits) == 1:
            return hits[0]["taxonId"], _taxon_label(hits[0]), 1.0
        if hits:
            key = _fold(text)
            rec = [t for t in hits if any(_fold(n["name"]) == key and n["isRecommended"]
                                          for n in t["names"])]
            t = rec[0] if len(rec) == 1 else self._species_over_subspecies(hits)
            if t is None:
                raise NoMatch("namnet matchar flera taxa: " +
                              ", ".join(_taxon_label(h) for h in hits[:5]) +
                              ". Ange taxon-id i stället")
            return t["taxonId"], _taxon_label(t), 1.0
        t, _, sim = self._nearest(text)
        return t["taxonId"], _taxon_label(t), sim


def _split_taxa(text):
    """(taxon-id, namn) ur fritextrutan. Komma, semikolon, tabb och radbrytning
    avgränsar. En post med bara siffror är taxon-id (flera id får också
    avgränsas med blanksteg, som tidigare); allt annat är ett artnamn."""
    ids, names = [], []
    for token in re.split(r"[,;\t\r\n]+", text or ""):
        token = " ".join(token.split())
        if not token:
            continue
        if _ID_TOKEN.match(token):
            ids.extend(int(x) for x in token.split())
        elif token not in names:
            names.append(token)
    return ids, names


def _resolve_taxa(text, api_key, messages):
    """Taxon-id för fritextrutan, där artnamn slås upp i Dyntaxa. Varje namn
    loggas med sin träff; närmaste träff varnas om så att den kan kontrolleras.
    Ett namn som inte kan matchas stoppar körningen, eftersom en sökning utan
    det taxonet annars skulle se ut att lyckas."""
    ids, names = _split_taxa(text)
    if not names:
        return ids
    arcpy.SetProgressor("step", "Slår upp artnamn i Dyntaxa...", 0, len(names), 1)
    _log(messages, "Slår upp {} artnamn i Dyntaxa:".format(len(names)))
    dyntaxa = Dyntaxa(api_key)
    failed = []
    for i, name in enumerate(names, 1):
        arcpy.SetProgressorLabel("Slår upp artnamn {} av {}: {}".format(i, len(names), name))
        try:
            taxon_id, label, sim = dyntaxa.resolve(name)
        except NoMatch as exc:
            failed.append("{}: {}".format(name, exc))
        else:
            if sim >= 1.0:
                _log(messages, "  {} -> {} ({})".format(name, taxon_id, label))
            else:
                _warn(messages, "  {} -> {} ({}), närmaste träff {:.0f} %. Kontrollera att "
                                "det är rätt taxon.".format(name, taxon_id, label, sim * 100))
            if taxon_id not in ids:
                ids.append(taxon_id)
        arcpy.SetProgressorPosition(i)
    arcpy.ResetProgressor()
    if failed:
        raise ValueError(
            "{} av {} artnamn kunde inte matchas i Dyntaxa. Rätta stavningen eller ange "
            "taxon-id:\n  {}".format(len(failed), len(names), "\n  ".join(failed)))
    return ids


# =============================================================================
# Referenslistor: inbakade eller cachade under %LOCALAPPDATA%
# =============================================================================

def _cache_path(area_type):
    return os.path.join(CACHE_DIR, "areas_{}.json".format(area_type))


def _load_areas(area_type):
    """Lista med (featureId, namn) för en områdestyp. Cachen vinner över de
    inbakade listorna, så en uppdatering slår igenom. Aldrig nätanrop härifrån:
    den här funktionen anropas från updateParameters."""
    path = _cache_path(area_type)
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, list):
                return [(str(a["id"]), a["name"]) for a in data]
            # aldre cacheformat: {featureId: namn}
            return sorted(data.items(), key=lambda item: item[1])
        except (OSError, ValueError, KeyError, TypeError):
            pass
    builtin = BUILTIN_AREAS.get(area_type)
    if builtin:
        return sorted(builtin.items(), key=lambda item: item[1])
    return []


def _area_labels(pairs):
    """{etikett: featureId} for en lista med (featureId, namn).

    Områdesnamn är inte unika. 187 av Sveriges 2326 socknar delar namn med
    minst en annan socken, och för skyddad natur är det 857 av 7224. Att slå
    upp ett område på namn väljer då godtyckligt ett av dem och söker tyst på
    fel plats. Namn som förekommer flera gånger får därför sitt featureId i
    etiketten."""
    counts = {}
    for _, name in pairs:
        counts[name] = counts.get(name, 0) + 1
    labels = {}
    for feature_id, name in pairs:
        if counts[name] == 1:
            labels[name] = feature_id
        else:
            labels["{} ({})".format(name, feature_id)] = feature_id
    return labels


def _download_areas(area_type, api_key):
    """Hämta alla områden av en typ och skriv till cachen. Returnerar antalet.

    Hämtas i ETT anrop med stort take. /Areas sidindelas inte stabilt: samma
    fråga med skip och take=500 gav 1931 unika featureId och take=1000 gav
    2315, av 2433 faktiska socknar. Sidorna är alltså inte konsekvent
    sorterade, så skip hoppar över poster och upprepar andra utan att fela.
    Ett enda anrop ger hela mängden och inga dubbletter. Ingen av de
    områdestyper verktyget erbjuder är större än 7 224 poster.
    """
    probe = _request("{}/Areas?areaTypes={}&take=1".format(API_BASE, area_type),
                     api_key, timeout=60)
    total = probe.get("totalCount") or 0
    if total == 0:
        return 0

    url = "{}/Areas?areaTypes={}&take={}".format(API_BASE, area_type, total)
    data = _request(url, api_key, timeout=180)
    records = data.get("records") or []
    if len(records) < total:
        raise ValueError(
            "API:et returnerade {} av {} områden för {}. Försök igen."
            .format(len(records), total, area_type)
        )

    areas = [{"id": str(r["featureId"]), "name": r["name"]} for r in records]
    areas.sort(key=lambda area: area["name"])

    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(_cache_path(area_type), "w", encoding="utf-8") as handle:
        json.dump(areas, handle, ensure_ascii=False, indent=0)
    return len(areas)


# =============================================================================
# Förinställningar
# =============================================================================
# En förinställning är en JSON-fil med värdena för sökparametrarna. Utdata och
# API-nyckel sparas aldrig: nyckeln är en hemlighet och utdata är per körning.

def _preset_path(name):
    safe = "".join(c for c in name if c.isalnum() or c in " -_()").strip()
    if not safe:
        raise ValueError("Namnet på förinställningen innehåller inga giltiga tecken.")
    return os.path.join(PRESET_DIR, safe + ".json")


def _list_presets():
    try:
        names = [f[:-5] for f in os.listdir(PRESET_DIR) if f.lower().endswith(".json")]
    except OSError:
        return []
    return sorted(names)


def _save_preset(name, parameters, first, last):
    """Spara parametrarna first..last (inklusive) under ett namn."""
    values = {}
    for index in range(first, last + 1):
        parameter = parameters[index]
        if parameter.datatype == "Feature Set":
            continue                      # en ritad polygon går inte att serialisera
        values[parameter.name] = parameter.valueAsText

    os.makedirs(PRESET_DIR, exist_ok=True)
    payload = {
        "name": name,
        "saved": datetime.datetime.now().isoformat(timespec="seconds"),
        "values": values,
    }
    path = _preset_path(name)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    return path


def _apply_preset(name, parameters, first, last):
    """Läs en förinställning och skriv in värdena i parametrarna."""
    path = _preset_path(name)
    if not os.path.isfile(path):
        return False
    try:
        with open(path, "r", encoding="utf-8") as handle:
            values = (json.load(handle) or {}).get("values") or {}
    except (OSError, ValueError):
        return False

    for index in range(first, last + 1):
        parameter = parameters[index]
        if parameter.name not in values:
            continue
        if parameter.datatype == "Feature Set":
            continue
        text = values[parameter.name]
        if text in (None, ""):
            parameter.value = None
        elif parameter.datatype == "Boolean":
            parameter.value = str(text).lower() == "true"
        else:
            parameter.value = text
    return True


def _delete_preset(name):
    path = _preset_path(name)
    if os.path.isfile(path):
        os.remove(path)
        return True
    return False


# =============================================================================
# Sökområde
# =============================================================================

_SCHEMA_PATH = None


def _polygon_schema():
    """Tom polygon-featureklass i SWEREF 99 TM, standardvärde för Feature
    Set-parametern så att dialogens ritverktyg ritar polygoner.

    Unikt namn i stället för Exists/Delete på ett fast namn: memory delas av
    hela Pro-sessionen, och Delete där har felat oförutsägbart. Samma klass
    återanvänds inom processen, eftersom getParameterInfo anropas ofta."""
    global _SCHEMA_PATH
    if _SCHEMA_PATH and arcpy.Exists(_SCHEMA_PATH):
        return _SCHEMA_PATH
    name = "aoi_schema_{}".format(uuid.uuid4().hex[:12])
    arcpy.management.CreateFeatureclass("memory", name, "POLYGON",
                                        spatial_reference=arcpy.SpatialReference(SWEREF99TM))
    _SCHEMA_PATH = "memory/" + name
    return _SCHEMA_PATH


def _aoi_mode(parameter):
    """Valt sätt att avgränsa, med äldre etiketter översatta. Tomt blir AOI_NONE."""
    text = (parameter.valueAsText or "").strip()
    text = AOI_ALIASES.get(text, text)
    return text if text in (AOI_POLYGONS, AOI_EXTENT) else AOI_NONE


def _valid_sr(sr):
    # factoryCode 0 kan vara en giltig egen projektion; titta på definitionen.
    return sr is not None and bool(sr.factoryCode or sr.exportToString())


def _is_layer(value):
    """Sant för ett kartlager (arcpy.mp.Layer). Ett lager kan vara stort, så
    det räknas inte i updateMessages."""
    return hasattr(value, "isFeatureLayer") or type(value).__name__ == "Layer"


def _aoi_polygons(aoi_value):
    """Polygonerna i Feature Set-parametern, i sitt eget koordinatsystem.

    Värdet är ett Layer (med urval), ett ritat record set eller en sökväg.
    SearchCursor och Describe fungerar på alla tre, och på ett lager med urval
    ger markören bara de valda objekten. Standardvärdet är en tom polygonklass,
    så "inget ritat och inget lager valt" är inte None utan noll polygoner."""
    if aoi_value is None:
        raise ValueError("Rita minst en polygon i kartan eller välj ett polygonlager.")

    sr = getattr(arcpy.Describe(aoi_value), "spatialReference", None)
    if not _valid_sr(sr):
        # projectAs() på en geometri utan koordinatsystem returnerar indata
        # oförändrat i stället för att fela, vilket ger tyst fel geografi.
        raise ValueError(
            "Polygonerna saknar koordinatsystem. Ange ett koordinatsystem för "
            "lagret innan sökningen körs."
        )

    shapes = []
    with arcpy.da.SearchCursor(aoi_value, ["SHAPE@"]) as cursor:
        for (shape,) in cursor:
            if shape is not None and shape.area > 0:
                shapes.append(shape)
    if not shapes:
        raise ValueError("Rita minst en polygon i kartan eller välj ett polygonlager.")
    return shapes, sr


def _active_map_sr():
    try:
        active = arcpy.mp.ArcGISProject("CURRENT").activeMap
        if active is not None and _valid_sr(active.spatialReference):
            return active.spatialReference, active.name
    except Exception:
        pass
    return None, None


def _aoi_from_extent(value, text, messages=None):
    """En GPExtent-parameter som förtätad rektangel i sitt eget koordinatsystem.

    .value är ett geoprocessing-extentobjekt, inte arcpy.Extent. Hörnen är
    vanliga tal. Koordinatsystemet följer bara med när utbredningen kommer från
    ett lager eller en datakälla, och då bara som WKT2 i valueAsText efter de
    fyra talen. Inskrivna koordinater har inget; de tolkas i den aktiva kartans
    koordinatsystem, eftersom en utbredning vald i dialogen anges i kartans
    koordinater. Utan aktiv karta (fristående skript) antas SWEREF 99 TM.
    """
    if value is None or not text:
        raise ValueError("Ange en utbredning.")
    xmin, ymin, xmax, ymax = (float(value.XMin), float(value.YMin),
                              float(value.XMax), float(value.YMax))
    if not (xmax > xmin and ymax > ymin):
        raise ValueError("Utbredningen har ingen yta.")

    sr = None
    parts = text.split(" ", 4)
    if len(parts) == 5 and parts[4].strip():
        sr = arcpy.SpatialReference()
        try:
            sr.loadFromString(parts[4].strip())
        except Exception:
            sr = None
    if _valid_sr(sr):
        source = "utbredningens eget koordinatsystem"
    else:
        sr, map_name = _active_map_sr()
        if _valid_sr(sr):
            source = "den aktiva kartans koordinatsystem ({})".format(map_name)
        else:
            sr = arcpy.SpatialReference(SWEREF99TM)
            source = "ingen aktiv karta, så SWEREF 99 TM antas"
    _log(messages, "  Utbredningen tolkas i {}: {}.".format(sr.name, source))

    # Förtäta kanterna, så att en utbredning i ett annat system inte blir en
    # för liten fyrhörning efter omprojicering till WGS84.
    n = EXTENT_DENSIFY
    pts = ([(xmin + (xmax - xmin) * i / n, ymin) for i in range(n)]
           + [(xmax, ymin + (ymax - ymin) * i / n) for i in range(n)]
           + [(xmax - (xmax - xmin) * i / n, ymax) for i in range(n)]
           + [(xmin, ymax - (ymax - ymin) * i / n) for i in range(n)])
    poly = arcpy.Polygon(arcpy.Array([arcpy.Point(x, y) for x, y in pts]), sr)
    return [poly], sr


def _geojson_wgs84(shapes, source_sr):
    """Polygoner som SOS-geometrier (GeoJSON-polygoner i WGS84).

    En del i en arcpy-polygon är en yttre ring följd av eventuella hål, åtskilda
    av None. Varje ring blir en egen koordinatlista, så att hål förblir hål."""
    if not _valid_sr(source_sr):
        raise ValueError("Sökområdet saknar koordinatsystem.")
    wgs84 = arcpy.SpatialReference(WGS84)
    geometries = []
    for shape in shapes:
        if source_sr.factoryCode != WGS84:
            shape = shape.projectAs(wgs84)
        if shape is None or shape.pointCount == 0:
            continue
        for part in shape:
            rings, ring = [], []
            for point in list(part) + [None]:
                if point is not None:
                    ring.append([round(point.X, 7), round(point.Y, 7)])
                    continue
                if len(ring) >= 3:
                    if ring[0] != ring[-1]:
                        ring.append(ring[0])
                    rings.append(ring)
                ring = []
            if rings:
                geometries.append({"type": "polygon", "coordinates": rings})
    if not geometries:
        raise ValueError("Sökområdet kunde inte omvandlas till WGS84.")
    return geometries


def _geometry_summary(geometries):
    """Antal polygoner, hörn och omslutande rektangel i WGS84, för loggen."""
    coords = [c for g in geometries for ring in g["coordinates"] for c in ring]
    lons = [c[0] for c in coords]
    lats = [c[1] for c in coords]
    return ("{} polygon(er), {} hörn, longitud {:.5f} till {:.5f}, "
            "latitud {:.5f} till {:.5f} (WGS84)".format(
                len(geometries), len(coords), min(lons), max(lons),
                min(lats), max(lats)))


def _aoi_geometries(parameters, messages=None):
    """SOS-geometrierna för vald avgränsning, eller [] utan polygon/utbredning."""
    mode = _aoi_mode(parameters[P_AOI_MODE])
    if mode == AOI_POLYGONS:
        shapes, sr = _aoi_polygons(parameters[P_AOI].value)
        _log(messages, "  Avgränsning: {} polygon(er) ur lager eller ritning, {}.".format(
            len(shapes), sr.name))
    elif mode == AOI_EXTENT:
        shapes, sr = _aoi_from_extent(parameters[P_AOI_EXTENT].value,
                                      parameters[P_AOI_EXTENT].valueAsText, messages)
    else:
        return []
    return _geojson_wgs84(shapes, sr)


# =============================================================================
# Sökfilter
# =============================================================================
# Varning: SOS API tar emot okända egenskaper utan att klaga och struntar i dem.
# Ett felstavat eller felplacerat fältnamn ger alltså inget fel, bara ett
# resultat utan det filtret. Ändra inget här utan att kontrollera mot ett
# faktiskt antal träffar.

def _date_range(preset, start_date, end_date):
    """(startdatum, slutdatum) som ISO-strängar för en vald tidsperiod."""
    today = datetime.date.today()

    if preset == "Alla år":
        return None, None
    if preset == "Innevarande år":
        return "{}-01-01".format(today.year), today.isoformat()
    if preset == "Föregående år":
        return "{}-01-01".format(today.year - 1), "{}-12-31".format(today.year - 1)
    if preset == "Senaste 5 åren":
        return "{}-01-01".format(today.year - 4), today.isoformat()
    if preset == "Senaste 25 åren":
        return "{}-01-01".format(today.year - 24), today.isoformat()

    # Anpassat
    return start_date, end_date


def build_filter(taxon_ids=None, include_underlying=True, only_species=False,
                 redlist_categories=None, taxon_list_ids=None,
                 taxon_list_operator="Merge", only_invasive=False,
                 date_preset="Alla år", start_date=None, end_date=None,
                 date_filter_type="BetweenStartDateAndEndDate",
                 time_ranges=None, modified_from=None, modified_to=None,
                 geometries=None, areas=None, consider_accuracy=False,
                 outside_sweden=True, max_accuracy=None,
                 occurrence_status="present", not_recovered="NoFilter",
                 determination="NotUnsureDetermination",
                 verification="BothVerifiedAndNotVerified",
                 bird_nest_limit=None, provider_ids=None):
    """Bygg en SearchFilterDto. Tar bara vanliga pythonvärden, så att den går
    att testa utan geoprocessing."""
    search = {}

    # --- Taxa ---------------------------------------------------------------
    taxon = {}
    if taxon_ids:
        taxon["ids"] = list(taxon_ids)
        taxon["includeUnderlyingTaxa"] = bool(include_underlying)
    if redlist_categories:
        taxon["redListCategories"] = list(redlist_categories)
    if taxon_list_ids:
        taxon["taxonListIds"] = list(taxon_list_ids)
        taxon["taxonListOperator"] = taxon_list_operator or "Merge"
    if only_invasive:
        taxon["isInvasiveInSweden"] = True
    if only_species:
        taxon["taxonCategories"] = [17]       # 17 = Art i vokabuläret TaxonCategory
    if taxon:
        search["taxon"] = taxon

    # --- Tid ----------------------------------------------------------------
    start, end = _date_range(date_preset, start_date, end_date)
    date = {}
    if start:
        date["startDate"] = start
    if end:
        date["endDate"] = end
    if start or end:
        date["dateFilterType"] = date_filter_type
    if time_ranges:
        date["timeRanges"] = list(time_ranges)
    if date:
        search["date"] = date

    # modifiedDate ligger på toppnivå. Under "date" tas den emot men ignoreras.
    if modified_from or modified_to:
        modified = {}
        if modified_from:
            modified["from"] = modified_from
        if modified_to:
            modified["to"] = modified_to
        search["modifiedDate"] = modified

    # --- Geografi -----------------------------------------------------------
    geographics = {}
    if geometries:
        geographics["geometries"] = list(geometries)
    if areas:
        geographics["areas"] = list(areas)
    if max_accuracy:
        geographics["maxAccuracy"] = int(max_accuracy)
    if consider_accuracy:
        geographics["considerObservationAccuracy"] = True
    if outside_sweden:
        geographics["includeObservationsOutsideSweden"] = True
    if geographics:
        search["geographics"] = geographics

    # --- Fyndegenskaper -----------------------------------------------------
    if occurrence_status and occurrence_status != "present":
        search["occurrenceStatus"] = occurrence_status
    if not_recovered and not_recovered != "NoFilter":
        search["notRecoveredFilter"] = not_recovered
    if determination and determination != "NoFilter":
        search["determinationFilter"] = determination
    if verification and verification != "BothVerifiedAndNotVerified":
        search["verificationStatus"] = verification
    if bird_nest_limit:
        search["birdNestActivityLimit"] = int(bird_nest_limit)

    # --- Dataset ------------------------------------------------------------
    if provider_ids:
        search["dataProvider"] = {"ids": list(provider_ids)}

    search["output"] = {"fieldSet": "All"}
    return search


# =============================================================================
# Hämtning
# =============================================================================

def _count(search_filter, api_key):
    url = "{}/Observations/Count".format(API_BASE)
    result = _request(url, api_key, search_filter)
    if isinstance(result, dict):
        return result.get("totalCount") or 0
    return int(result or 0)


def _fetch(search_filter, api_key, max_records, messages):
    """Hämta alla poster via SearchByCursor.

    /Observations/Search klarar bara skip + take <= 50 000. SearchByCursor har
    ingen sådan gräns och sidindelas med ?cursor=<nextCursor> ur föregående svar.
    Frågeparametern heter cursor. Andra namn tas emot utan fel och ger första
    sidan om och om igen.
    """
    observations = []
    cursor = None
    page = 0

    while True:
        url = "{}/Observations/SearchByCursor?take={}".format(API_BASE, TAKE)
        if cursor:
            url += "&cursor=" + urllib.parse.quote(cursor)

        data = _request(url, api_key, search_filter)
        records = data.get("records") or []
        cursor = data.get("nextCursor")
        page += 1

        observations.extend(records)
        arcpy.SetProgressorLabel(
            "Hämtar observationer: {:,} av {:,}".format(
                len(observations), data.get("totalCount") or 0).replace(",", " "))
        arcpy.SetProgressorPosition(len(observations))

        if max_records and len(observations) >= max_records:
            observations = observations[:max_records]
            break
        if not records or not cursor or len(records) < TAKE:
            break

    _log(messages, "  {} sidor hämtade.".format(page))
    return observations


# =============================================================================
# Featureklass
# =============================================================================

def _coerce(value, field_type):
    if value is None:
        return None
    if field_type == "LONG":
        try:
            return int(round(float(value)))
        except (TypeError, ValueError):
            return None
    if field_type == "DOUBLE":
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    if field_type == "DATE":
        return _to_datetime(value)
    if isinstance(value, bool):
        return "Ja" if value else "Nej"
    text = str(value)
    return text if text != "" else None


def _is_network_path(path):
    """Sant om sökvägen ligger på en nätverksresurs (UNC eller mappad nätverksenhet)."""
    norm = (path or "").replace("/", "\\")
    if norm.startswith("\\\\"):
        return True
    drive = os.path.splitdrive(norm)[0]
    if len(drive) == 2 and drive[1] == ":":
        try:
            import ctypes
            return ctypes.windll.kernel32.GetDriveTypeW(drive + "\\") == 4   # DRIVE_REMOTE
        except Exception:
            return False
    return False


def _local_scratch_gdb():
    """Lokal geodatabas att bygga utdata i, och en mapp att ta bort efteråt (eller None).

    arcpy.env.scratchGDB följer miljön Scratch Workspace. Pekar den på en
    nätverksresurs, eller saknas den, skapas en egen geodatabas i temp."""
    try:
        gdb = arcpy.env.scratchGDB
    except Exception:
        gdb = None
    if gdb and not _is_network_path(gdb) and arcpy.Exists(gdb):
        return gdb, None
    folder = tempfile.mkdtemp(prefix="fynddata_")
    arcpy.management.CreateFileGDB(folder, "scratch.gdb")
    return os.path.join(folder, "scratch.gdb"), folder


def _build_feature_class(out_fc, observations, out_sr, messages):
    """Skapa featureklassen och skriv in observationerna.

    Ligger utdata på en nätverksresurs byggs featureklassen lokalt och kopieras
    dit i ett enda steg. På en filserver kostar varje geobehandlingsanrop mot
    geodatabasen ungefär lika mycket oavsett storlek (uppmätt 16-27 s för
    CreateFeatureclass, AddField och Delete), så 57 AddField tog 13 minuter medan
    ExportFeatures av den färdiga featureklassen tar ett av dessa anrop.

    En shapefile byggs alltid i en lokal geodatabas och skrivs med
    ExportFeatures. Shapefiles saknar null i text- och talfält, och en
    InsertCursor avvisar None där ("The field is not nullable"), medan
    ExportFeatures gör som ArcGIS alltid gör vid export till shapefile: tom
    text blir ett blanksteg, tomt tal 0 och tomt datum förblir tomt."""
    workspace = os.path.dirname(out_fc)

    if not workspace or not arcpy.Exists(workspace):
        raise ValueError("Arbetsytan '{}' finns inte.".format(workspace))

    is_shapefile = os.path.basename(out_fc).lower().endswith(".shp")
    remote = _is_network_path(workspace)
    if not remote and not is_shapefile:
        if arcpy.Exists(out_fc):
            arcpy.management.Delete(out_fc)
        return _write_points(out_fc, observations, out_sr, messages)

    gdb, cleanup = _local_scratch_gdb()
    staged = os.path.join(gdb, "fynddata_" + uuid.uuid4().hex[:12])
    if remote:
        _log(messages, "Utdata ligger på en nätverksresurs. Bygger featureklassen lokalt "
                       "i {} och kopierar den sedan dit.".format(gdb))
    if is_shapefile:
        _log(messages, "Shapefiles saknar tomma värden: tom text skrivs som ett blanksteg och "
                       "tomma tal som 0, som när ArcGIS exporterar till shapefile. Tomma datum "
                       "förblir tomma.")
    try:
        written = _write_points(staged, observations, out_sr, messages,
                                shapefile_names=is_shapefile)

        arcpy.SetProgressor("default", "Skriver featureklassen till {}...".format(out_fc))
        _log(messages, "Skriver {} punkter till {}".format(written, out_fc))
        started = time.time()
        if arcpy.Exists(out_fc):
            arcpy.management.Delete(out_fc)
        # Kopian ska vara exakt det som byggdes: inget omprojicerande eller
        # klippande från miljöinställningarna, lika lite som utan kopieringen.
        with arcpy.EnvManager(outputCoordinateSystem=out_sr, extent="MAXOF"):
            arcpy.conversion.ExportFeatures(staged, out_fc)
        _log(messages, "  Skrivet på {:.0f} s.".format(time.time() - started))
    finally:
        try:
            arcpy.management.Delete(staged)
            if cleanup:
                # En egen temp-geodatabas tas bort genom arcpy, som håller den
                # öppen; rmtree ensamt lämnar en tom .gdb-mapp efter sig.
                arcpy.management.Delete(gdb)
        except Exception:
            pass
        if cleanup:
            shutil.rmtree(cleanup, ignore_errors=True)
    return written


def _write_points(out_fc, observations, out_sr, messages, shapefile_names=False):
    """Skapa punktfeatureklassen out_fc med alla fält och skriv observationerna.

    shapefile_names: fältnamnen kortas till shapefilens 10 tecken redan här,
    så att de blir desamma som förut när featureklassen exporteras. Textfälten
    behåller full längd: ExportFeatures kortar värden över shapefilens 254 byte
    utan att säga något (uppmätt), så de räknas här och rapporteras."""
    workspace = os.path.dirname(out_fc)
    name = os.path.basename(out_fc)
    arcpy.SetProgressor("default", "Skapar featureklass med {} fält...".format(len(FIELD_MAP)))
    arcpy.management.CreateFeatureclass(workspace, name, "POINT",
                                        spatial_reference=out_sr)

    # Alla fält i ett anrop: AddField per fält är en schemaändring var.
    field_names = []
    descriptions = []
    for _, field, field_type, length, alias in FIELD_MAP:
        if shapefile_names:
            field = field[:10]
        descriptions.append([field, field_type, alias, length or ""])
        field_names.append(field)
    arcpy.management.AddFields(out_fc, descriptions)

    wgs84 = arcpy.SpatialReference(WGS84)
    same_sr = out_sr.factoryCode == WGS84

    written = 0
    skipped = 0
    too_long = {}          # fältnamn -> antal värden över 254 byte (bara shapefile)
    arcpy.SetProgressor("step", "Skriver poster...", 0, len(observations), 1)

    with arcpy.da.InsertCursor(out_fc, ["SHAPE@"] + field_names) as cursor:
        for index, observation in enumerate(observations):
            lon = _get_nested(observation, "location.decimalLongitude")
            lat = _get_nested(observation, "location.decimalLatitude")
            if lon is None or lat is None:
                skipped += 1
                continue

            point = arcpy.PointGeometry(arcpy.Point(float(lon), float(lat)), wgs84)
            if not same_sr:
                point = point.projectAs(out_sr)

            row = [point]
            for (path, _, field_type, _, _), field in zip(FIELD_MAP, field_names):
                value = _coerce(_get_nested(observation, path), field_type)
                if shapefile_names and isinstance(value, str) and \
                        len(value.encode("utf-8")) > 254:
                    too_long[field] = too_long.get(field, 0) + 1
                row.append(value)
            cursor.insertRow(row)
            written += 1

            if index % 500 == 0:
                arcpy.SetProgressorPosition(index)

    arcpy.SetProgressorPosition(len(observations))

    if skipped:
        _warn(messages,
              "{} observationer saknade koordinater och hoppades över.".format(skipped))
    if too_long:
        _warn(messages,
              "En shapefile rymmer högst 254 byte per textvärde, och längre värden kortas: "
              "{}. Välj en geodatabas för att behålla hela texten.".format(", ".join(
                  "{} i {}".format(n, f) for f, n in sorted(too_long.items()))))
    return written


# =============================================================================
# Körning
# =============================================================================
# Parameterindex. FIRST_SAVED..LAST_SAVED är det som en förinställning omfattar.
# Utdata och API-nyckel ligger utanför med flit.

# Parameternamnen i samma ordning som getParameterInfo returnerar dem. Indexen
# härleds ur listan, och getParameterInfo kontrollerar ordningen, så att ett
# tillagt eller flyttat fält inte tyst förskjuter dem.
PARAM_ORDER = (
    "out_fc", "api_key", "preset", "save_preset", "delete_preset",
    "taxon_ids", "include_underlying", "only_species", "redlist_categories",
    "taxon_lists", "taxon_list_operator", "only_invasive",
    "date_preset", "start_date", "end_date", "date_filter_type", "time_ranges",
    "modified_from", "modified_to",
    "aoi_mode", "aoi", "aoi_extent", "area_type", "area_names",
    "consider_accuracy", "outside_sweden",
    "max_accuracy", "occurrence_status", "not_recovered", "determination",
    "verification", "bird_nest", "providers", "out_sr", "max_records",
)
_IX = {name: index for index, name in enumerate(PARAM_ORDER)}

P_OUT, P_KEY = _IX["out_fc"], _IX["api_key"]
P_PRESET, P_SAVE_PRESET, P_DELETE_PRESET = _IX["preset"], _IX["save_preset"], _IX["delete_preset"]
P_TAXON_IDS, P_UNDERLYING = _IX["taxon_ids"], _IX["include_underlying"]
P_ONLY_SPECIES, P_REDLIST = _IX["only_species"], _IX["redlist_categories"]
P_TAXON_LISTS, P_LIST_OPERATOR = _IX["taxon_lists"], _IX["taxon_list_operator"]
P_INVASIVE = _IX["only_invasive"]
P_DATE_PRESET, P_START, P_END = _IX["date_preset"], _IX["start_date"], _IX["end_date"]
P_DATE_TYPE, P_TIME_RANGES = _IX["date_filter_type"], _IX["time_ranges"]
P_MODIFIED_FROM, P_MODIFIED_TO = _IX["modified_from"], _IX["modified_to"]
P_AOI_MODE, P_AOI, P_AOI_EXTENT = _IX["aoi_mode"], _IX["aoi"], _IX["aoi_extent"]
P_AREA_TYPE, P_AREA_NAMES = _IX["area_type"], _IX["area_names"]
P_CONSIDER_ACC, P_OUTSIDE_SWEDEN = _IX["consider_accuracy"], _IX["outside_sweden"]
P_MAX_ACC, P_OCCURRENCE = _IX["max_accuracy"], _IX["occurrence_status"]
P_NOT_RECOVERED, P_DETERMINATION = _IX["not_recovered"], _IX["determination"]
P_VERIFICATION, P_BIRD_NEST = _IX["verification"], _IX["bird_nest"]
P_PROVIDERS = _IX["providers"]
P_OUT_SR, P_MAX_RECORDS = _IX["out_sr"], _IX["max_records"]

FIRST_SAVED, LAST_SAVED = P_TAXON_IDS, P_MAX_RECORDS


def _collect(parameters):
    """Läs dialogen och returnera argumenten till build_filter."""
    area_type = parameters[P_AREA_TYPE].valueAsText
    area_code = _code_for(AREA_TYPES, area_type) if area_type else None
    areas = []
    if area_code:
        lookup = _area_labels(_load_areas(area_code))
        missing = []
        for name in _clean_multi(parameters[P_AREA_NAMES]):
            feature_id = lookup.get(name)
            if feature_id is None:
                missing.append(name)
            else:
                areas.append({"areaType": area_code, "featureId": feature_id})
        if missing:
            raise ValueError(
                "Dessa områden känns inte igen för områdestypen {}: {}. "
                "Kör verktyget Uppdatera referenslistor om listan är gammal."
                .format(area_type, ", ".join(missing[:5]))
            )

    bird_label = parameters[P_BIRD_NEST].valueAsText
    bird_limit = None
    if bird_label:
        for number, text in BIRD_NEST:
            if text == bird_label:
                bird_limit = number
                break

    return dict(
        include_underlying=bool(parameters[P_UNDERLYING].value),
        only_species=bool(parameters[P_ONLY_SPECIES].value),
        redlist_categories=_codes_for(REDLIST, _clean_multi(parameters[P_REDLIST])),
        taxon_list_ids=_codes_for(TAXON_LISTS, _clean_multi(parameters[P_TAXON_LISTS])),
        taxon_list_operator=_code_for(TAXON_LIST_OPERATOR,
                                      parameters[P_LIST_OPERATOR].valueAsText) or "Merge",
        only_invasive=bool(parameters[P_INVASIVE].value),
        date_preset=parameters[P_DATE_PRESET].valueAsText or "Alla år",
        start_date=_parse_date(parameters[P_START].value),
        end_date=_parse_date(parameters[P_END].value),
        date_filter_type=_code_for(DATE_FILTER_TYPES, parameters[P_DATE_TYPE].valueAsText)
                         or "OverlappingStartDateAndEndDate",
        time_ranges=_codes_for(TIME_RANGES, _clean_multi(parameters[P_TIME_RANGES])),
        modified_from=_parse_date(parameters[P_MODIFIED_FROM].value),
        modified_to=_parse_date(parameters[P_MODIFIED_TO].value),
        areas=areas,
        consider_accuracy=bool(parameters[P_CONSIDER_ACC].value),
        outside_sweden=bool(parameters[P_OUTSIDE_SWEDEN].value),
        max_accuracy=parameters[P_MAX_ACC].value,
        occurrence_status=_code_for(OCCURRENCE_STATUS,
                                    parameters[P_OCCURRENCE].valueAsText) or "present",
        not_recovered=_code_for(NOT_RECOVERED,
                                parameters[P_NOT_RECOVERED].valueAsText) or "NoFilter",
        determination=_code_for(DETERMINATION,
                                parameters[P_DETERMINATION].valueAsText) or "NoFilter",
        verification=_code_for(VERIFICATION, parameters[P_VERIFICATION].valueAsText)
                     or "BothVerifiedAndNotVerified",
        bird_nest_limit=bird_limit,
        provider_ids=_codes_for(PROVIDERS, _clean_multi(parameters[P_PROVIDERS])),
    )


def _describe_filter(search_filter):
    """Sökfiltret som läsbara rader i loggen. Gör det synligt vad som faktiskt
    skickades, eftersom API:et tyst struntar i det det inte känner igen."""
    lines = []
    taxon = search_filter.get("taxon") or {}
    if taxon.get("ids"):
        lines.append("  Taxon-id: {} st (underliggande taxa: {})".format(
            len(taxon["ids"]), "ja" if taxon.get("includeUnderlyingTaxa") else "nej"))
    if taxon.get("redListCategories"):
        lines.append("  Rödlistekategorier: " + ", ".join(taxon["redListCategories"]))
    if taxon.get("taxonListIds"):
        names = {i: n for i, n in TAXON_LISTS}
        lines.append("  Artlistor ({}): {}".format(
            taxon.get("taxonListOperator", "Merge"),
            ", ".join(names.get(i, str(i)) for i in taxon["taxonListIds"])))
    if taxon.get("taxonCategories"):
        lines.append("  Endast arter")
    if taxon.get("isInvasiveInSweden"):
        lines.append("  Endast främmande arter i Sverige")

    date = search_filter.get("date") or {}
    if date.get("startDate") or date.get("endDate"):
        lines.append("  Period: {} till {} ({})".format(
            date.get("startDate", "-"), date.get("endDate", "-"),
            date.get("dateFilterType")))
    if date.get("timeRanges"):
        lines.append("  Tid på dygnet: " + ", ".join(date["timeRanges"]))
    if search_filter.get("modifiedDate"):
        modified = search_filter["modifiedDate"]
        lines.append("  Registrerad/ändrad: {} till {}".format(
            modified.get("from", "-"), modified.get("to", "-")))

    geographics = search_filter.get("geographics") or {}
    if geographics.get("geometries"):
        lines.append("  Sökområde: " + _geometry_summary(geographics["geometries"]))
    if geographics.get("areas"):
        lines.append("  Områden: {} st".format(len(geographics["areas"])))
    if geographics.get("maxAccuracy"):
        lines.append("  Max koordinatnoggrannhet: {} m".format(
            geographics["maxAccuracy"]))
    if geographics.get("considerObservationAccuracy"):
        lines.append("  Tar hänsyn till fyndets noggrannhet mot området")
    if geographics.get("includeObservationsOutsideSweden"):
        lines.append("  Inkluderar fynd utanför Sverige")

    for key, label in (("occurrenceStatus", "Förekomst"),
                       ("notRecoveredFilter", "Ej återfunna"),
                       ("determinationFilter", "Artbestämning"),
                       ("verificationStatus", "Verifiering"),
                       ("birdNestActivityLimit", "Lägsta häckningskriterium")):
        if key in search_filter:
            lines.append("  {}: {}".format(label, search_filter[key]))

    if search_filter.get("dataProvider"):
        names = {i: n for i, n in PROVIDERS}
        ids = search_filter["dataProvider"]["ids"]
        lines.append("  Dataset: " + ", ".join(names.get(i, str(i)) for i in ids))

    return lines or ["  (inga filter, hela databasen)"]


def _run(parameters, messages):
    """Hela körningen. Skild från execute() så att den går att driva direkt."""
    api_key = _api_key(parameters[P_KEY])
    out_fc = parameters[P_OUT].valueAsText
    max_records = parameters[P_MAX_RECORDS].value or 0
    out_sr = _spatial_reference(parameters[P_OUT_SR])

    # Förinställningar sköts innan sökningen, så att de sparas även om
    # sökningen sedan inte ger några träffar.
    if parameters[P_SAVE_PRESET].valueAsText:
        path = _save_preset(parameters[P_SAVE_PRESET].valueAsText.strip(),
                            parameters, FIRST_SAVED, LAST_SAVED)
        _log(messages, "Förinställning sparad: {}".format(path))
    if parameters[P_DELETE_PRESET].value and parameters[P_PRESET].valueAsText:
        if _delete_preset(parameters[P_PRESET].valueAsText):
            _log(messages, "Förinställning borttagen: {}".format(
                parameters[P_PRESET].valueAsText))

    arguments = _collect(parameters)
    arguments["taxon_ids"] = _resolve_taxa(parameters[P_TAXON_IDS].valueAsText,
                                           api_key, messages)
    arguments["geometries"] = _aoi_geometries(parameters, messages)
    search_filter = build_filter(**arguments)

    _log(messages, "Sökfilter:")
    for line in _describe_filter(search_filter):
        _log(messages, line)

    arcpy.SetProgressorLabel("Räknar träffar...")
    total = _count(search_filter, api_key)
    _log(messages, "Antal träffar i SOS: {:,}".format(total).replace(",", " "))

    if total == 0:
        _log(messages, "Sökningen gav inga träffar. Ingen featureklass skapades.")
        return 0

    if max_records and total > max_records:
        _warn(messages,
              "Träffarna ({:,}) överstiger max antal poster ({:,}). "
              "Resultatet blir avkortat.".format(total, max_records).replace(",", " "))

    arcpy.SetProgressor("step", "Hämtar observationer...", 0,
                        min(total, max_records) if max_records else total, TAKE)
    observations = _fetch(search_filter, api_key, max_records, messages)
    _log(messages, "{} observationer hämtade.".format(len(observations)))

    _log(messages, "Skapar featureklass: {}".format(out_fc))
    written = _build_feature_class(out_fc, observations, out_sr, messages)
    _log(messages, "{} punkter skrivna i {}.".format(
        written, out_sr.name if out_sr.name else "valt koordinatsystem"))
    return written


def _has_polygons(parameter):
    """Billig kontroll för updateMessages: finns minst en polygon?

    Ett kartlager räknas inte (det kan vara stort eller en tjänst); det prövas
    vid körningen. Ritade polygoner och sökvägar läses bara till första raden."""
    if not parameter.valueAsText:
        return False
    value = parameter.value
    if _is_layer(value):
        return True
    try:
        with arcpy.da.SearchCursor(value, ["OID@"]) as cursor:
            return next(iter(cursor), None) is not None
    except Exception:
        return True          # osäkert här; körningen ger ett läsbart fel


def _write_tool_metadata(tool_cls, toolbox_alias):
    """Skriv verktygets metadatafil med parameterförklaringar från TOOLTIPS.

    Pro läser verktygstipsen i dialogen från <verktygslåda>.<verktyg>.pyt.xml
    (elementet dialogReference per parameter). Filen skrivs bara om innehållet
    har ändrats, och den är gitignorerad: texten bor här i TOOLTIPS."""
    here = os.path.dirname(os.path.abspath(__file__))
    toolbox = os.path.splitext(os.path.basename(__file__))[0]
    path = os.path.join(here, "{}.{}.pyt.xml".format(toolbox, tool_cls.__name__))
    tips = TOOLTIPS.get(tool_cls.__name__, {})

    def html(text):
        body = escape(text).replace("\n", "</SPAN></P><P><SPAN>")
        return escape('<DIV STYLE="text-align:Left;"><P><SPAN>{}</SPAN></P></DIV>'.format(body))

    tool = tool_cls()
    params = []
    for item in tool.getParameterInfo():
        tip = tips.get(item.name)
        if not tip:
            continue
        params.append(
            '<param name="{n}" displayname="{d}" type="{t}" direction="{r}">'
            "<dialogReference>{h}</dialogReference>"
            "<pythonReference>{h}</pythonReference></param>".format(
                n=item.name, d=escape(item.displayName, {'"': "&quot;"}),
                t=item.parameterType, r=item.direction, h=html(tip))
        )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<metadata xml:lang="sv"><Esri><ArcGISFormat>1.0</ArcGISFormat></Esri>'
        '<tool name="{name}" displayname="{label}" toolboxalias="{alias}" xmlns="">'
        "<parameters>{params}</parameters><summary>{summary}</summary></tool>"
        "<dataIdInfo><idCitation><resTitle>{label}</resTitle></idCitation>"
        "<idAbs>{summary}</idAbs></dataIdInfo></metadata>\n"
    ).format(name=tool_cls.__name__, label=escape(tool.label), alias=toolbox_alias,
             params="".join(params), summary=html(tool.description))

    try:
        with open(path, encoding="utf-8") as handle:
            if handle.read() == xml:
                return
    except OSError:
        pass
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(xml)
    except OSError:
        pass                 # skrivskyddad plats: verktyget fungerar, utan tips


# =============================================================================
# Toolbox
# =============================================================================

class Toolbox:
    def __init__(self):
        self.label = "Fynddata: sök artfynd"
        self.alias = "fynddata"
        self.tools = [SokIFynddata, UppdateraReferenslistor]
        for tool in self.tools:
            _write_tool_metadata(tool, self.alias)


class SokIFynddata:

    def __init__(self):
        self.label = "Sök i Fynddata"
        self.description = (
            "Söker i SLU Artdatabankens Species Observation System och skriver "
            "resultatet till en punkt-featureklass. Filtren följer webb"
            "applikationen Fynddata: Taxa, Tid, Geografi, Fyndegenskaper och "
            "Dataset. Inställningar kan sparas som förinställningar och "
            "återanvändas."
        )
        self.canRunInBackground = False
        self._preset_memo = None
        self._area_memo = None

    # -- parametrar ----------------------------------------------------------

    def getParameterInfo(self):
        def parameter(name, label, datatype, kind="Optional", category=None,
                      multi=False, direction="Input"):
            item = arcpy.Parameter(displayName=label, name=name, datatype=datatype,
                                   parameterType=kind, direction=direction,
                                   multiValue=multi)
            if category:
                item.category = category
            return item

        out_fc = parameter("out_fc", "Utdata featureklass", "DEFeatureClass",
                           "Required", direction="Output")
        api_key = parameter("api_key", "API-nyckel (Ocp-Apim-Subscription-Key)",
                            "GPString")

        # -- Förinställningar --
        cat = "Förinställningar"
        preset = parameter("preset", "Använd förinställning", "GPString", category=cat)
        preset.filter.type = "ValueList"
        preset.filter.list = _list_presets()
        save_preset = parameter("save_preset", "Spara inställningarna som",
                                "GPString", category=cat)
        delete_preset = parameter("delete_preset", "Ta bort vald förinställning",
                                  "GPBoolean", category=cat)
        delete_preset.value = False

        # -- 1. Taxa --
        cat = "1. Taxa"
        taxon_ids = parameter("taxon_ids", "Taxa (artnamn eller taxon-id)",
                              "GPString", category=cat)
        # Flerradig textruta, annars tappar Pro radbrytningarna när en kolumn
        # klistras in från Excel och id:na smälter ihop till ett enda tal.
        taxon_ids.controlCLSID = "{E5456E51-0C41-4797-9EE4-5269820C6F0E}"
        underlying =parameter("include_underlying", "Inkludera underliggande taxa",
                               "GPBoolean", category=cat)
        underlying.value = True
        only_species = parameter("only_species", "Inkludera endast arter",
                                 "GPBoolean", category=cat)
        only_species.value = False
        redlist = parameter("redlist_categories", "Rödlistekategorier", "GPString",
                            category=cat, multi=True)
        redlist.filter.type = "ValueList"
        redlist.filter.list = _labels(REDLIST)
        lists = parameter("taxon_lists", "Artlistor", "GPString",
                          category=cat, multi=True)
        lists.filter.type = "ValueList"
        lists.filter.list = _labels(TAXON_LISTS)
        operator = parameter("taxon_list_operator", "Artlistornas roll",
                             "GPString", category=cat)
        operator.filter.type = "ValueList"
        operator.filter.list = _labels(TAXON_LIST_OPERATOR)
        operator.value = _labels(TAXON_LIST_OPERATOR)[0]
        invasive = parameter("only_invasive", "Endast främmande arter i Sverige",
                             "GPBoolean", category=cat)
        invasive.value = False

        # -- 2. Tid --
        cat = "2. Tid"
        date_preset = parameter("date_preset", "Tidsperiod", "GPString", category=cat)
        date_preset.filter.type = "ValueList"
        date_preset.filter.list = DATE_PRESETS
        date_preset.value = DATE_PRESETS[0]
        start = parameter("start_date", "Från", "GPDate", category=cat)
        end = parameter("end_date", "Till", "GPDate", category=cat)
        date_type = parameter("date_filter_type", "Hur perioden jämförs",
                              "GPString", category=cat)
        date_type.filter.type = "ValueList"
        date_type.filter.list = _labels(DATE_FILTER_TYPES)
        # Förval som i Fynddata, där Inkludera periodfynd inte är ikryssat.
        date_type.value = _label_for(DATE_FILTER_TYPES, "BetweenStartDateAndEndDate")
        time_ranges = parameter("time_ranges", "Tid på dygnet", "GPString",
                                category=cat, multi=True)
        time_ranges.filter.type = "ValueList"
        time_ranges.filter.list = _labels(TIME_RANGES)
        modified_from = parameter("modified_from", "Registrerad/ändrad från",
                                  "GPDate", category=cat)
        modified_to = parameter("modified_to", "Registrerad/ändrad till",
                                "GPDate", category=cat)

        # -- 3. Geografi --
        cat = "3. Geografi"
        aoi_mode = parameter("aoi_mode", "Avgränsa området med", "GPString",
                             category=cat)
        aoi_mode.filter.type = "ValueList"
        aoi_mode.filter.list = [AOI_NONE, AOI_POLYGONS, AOI_EXTENT]
        aoi_mode.value = AOI_NONE
        # Båda är Optional i ramverket; updateMessages kräver den som valts.
        aoi = parameter("aoi", "Polygoner", "GPFeatureRecordSetLayer", category=cat)
        aoi.filter.list = ["Polygon"]
        # En tom polygonklass som standardvärde gör att pennan i dialogen ritar
        # polygoner. Följden är att "inget valt" inte är None utan noll objekt.
        aoi.value = _polygon_schema()
        aoi_extent = parameter("aoi_extent", "Utbredning", "GPExtent", category=cat)
        area_type = parameter("area_type", "Områdestyp", "GPString", category=cat)
        area_type.filter.type = "ValueList"
        area_type.filter.list = _labels(AREA_TYPES)
        area_names = parameter("area_names", "Områden", "GPString",
                               category=cat, multi=True)
        area_names.filter.type = "ValueList"
        area_names.filter.list = []
        consider_acc = parameter("consider_accuracy",
                                 "Ta hänsyn till fyndets noggrannhet mot området",
                                 "GPBoolean", category=cat)
        consider_acc.value = False
        outside = parameter("outside_sweden", "Inkludera fynd utanför Sverige",
                            "GPBoolean", category=cat)
        outside.value = True                # som i Fynddata

        # -- 4. Fyndegenskaper --
        cat = "4. Fyndegenskaper"
        max_acc = parameter("max_accuracy", "Max koordinatnoggrannhet (m)",
                            "GPLong", category=cat)
        occurrence = parameter("occurrence_status", "Förekomst", "GPString",
                               category=cat)
        occurrence.filter.type = "ValueList"
        occurrence.filter.list = _labels(OCCURRENCE_STATUS)
        occurrence.value = _labels(OCCURRENCE_STATUS)[0]
        not_recovered = parameter("not_recovered", "Ej återfunna fynd", "GPString",
                                  category=cat)
        not_recovered.filter.type = "ValueList"
        not_recovered.filter.list = _labels(NOT_RECOVERED)
        not_recovered.value = _labels(NOT_RECOVERED)[0]
        determination = parameter("determination", "Artbestämning", "GPString",
                                  category=cat)
        determination.filter.type = "ValueList"
        determination.filter.list = _labels(DETERMINATION)
        determination.value = _label_for(DETERMINATION, "NotUnsureDetermination")
        verification = parameter("verification", "Verifieringsstatus", "GPString",
                                 category=cat)
        verification.filter.type = "ValueList"
        verification.filter.list = _labels(VERIFICATION)
        verification.value = _labels(VERIFICATION)[0]
        bird_nest = parameter("bird_nest", "Lägsta häckningskriterium (fåglar)",
                              "GPString", category=cat)
        bird_nest.filter.type = "ValueList"
        bird_nest.filter.list = [text for _, text in BIRD_NEST]

        # -- 5. Dataset --
        cat = "5. Dataset"
        providers = parameter("providers", "Dataset", "GPString",
                              category=cat, multi=True)
        providers.filter.type = "ValueList"
        providers.filter.list = _labels(PROVIDERS)
        providers.value = [label for code, label in PROVIDERS
                           if code not in DEFAULT_EXCLUDED_PROVIDERS]

        # -- 6. Utdata --
        cat = "6. Utdata"
        out_sr = parameter("out_sr", "Koordinatsystem", "GPCoordinateSystem",
                           category=cat)
        out_sr.value = arcpy.SpatialReference(SWEREF99TM).exportToString()
        max_records = parameter("max_records", "Max antal poster", "GPLong",
                                category=cat)

        params = [out_fc, api_key,
                  preset, save_preset, delete_preset,
                  taxon_ids, underlying, only_species, redlist, lists, operator, invasive,
                  date_preset, start, end, date_type, time_ranges,
                  modified_from, modified_to,
                  aoi_mode, aoi, aoi_extent, area_type, area_names, consider_acc, outside,
                  max_acc, occurrence, not_recovered, determination, verification,
                  bird_nest,
                  providers,
                  out_sr, max_records]
        if tuple(item.name for item in params) != PARAM_ORDER:
            raise RuntimeError("Parameterordningen stämmer inte med PARAM_ORDER.")
        return params

    def isLicensed(self):
        return True

    # -- dialoglogik ---------------------------------------------------------

    def updateParameters(self, parameters):
        # Håll listan över förinställningar aktuell utan att röra valet.
        presets = _list_presets()
        if parameters[P_PRESET].filter.list != presets:
            parameters[P_PRESET].filter.list = presets

        # Läs in en förinställning först när valet ändras, annars skrivs
        # användarens egna ändringar över vid varje tangenttryckning.
        chosen = parameters[P_PRESET].valueAsText
        if chosen and chosen != self._preset_memo:
            self._preset_memo = chosen
            _apply_preset(chosen, parameters, FIRST_SAVED, LAST_SAVED)
        elif not chosen:
            self._preset_memo = None

        # Områdeslistan byts när områdestypen byts. Läses från disk, aldrig
        # över nätet: updateParameters körs vid varje tangenttryckning.
        area_type = parameters[P_AREA_TYPE].valueAsText
        if area_type != self._area_memo:
            self._area_memo = area_type
            code = _code_for(AREA_TYPES, area_type) if area_type else None
            names = sorted(_area_labels(_load_areas(code))) if code else []
            parameters[P_AREA_NAMES].filter.list = names
            # Behåll de valda områdena som finns kvar i den nya listan. Att
            # blint nolla valet här tömde parametern när verktyget anropas från
            # ett skript, där områdestyp och områden sätts i samma anrop.
            chosen = _clean_multi(parameters[P_AREA_NAMES])
            keep = [name for name in chosen if name in names]
            if keep != chosen:
                parameters[P_AREA_NAMES].value = ";".join(keep) if keep else None

        # Från- och tilldatum är bara meningsfulla för Anpassat.
        custom = parameters[P_DATE_PRESET].valueAsText == "Anpassat"
        parameters[P_START].enabled = custom
        parameters[P_END].enabled = custom

        # Äldre etikett från skript översätts innan ramverket prövar värdet
        # mot listan. Bara den valda avgränsningens parameter är aktiv.
        mode_parameter = parameters[P_AOI_MODE]
        alias = AOI_ALIASES.get(mode_parameter.valueAsText or "")
        if alias:
            mode_parameter.value = alias
        mode = _aoi_mode(mode_parameter)
        parameters[P_AOI].enabled = mode == AOI_POLYGONS
        parameters[P_AOI_EXTENT].enabled = mode == AOI_EXTENT
        return

    def updateMessages(self, parameters):
        _check_api_key(parameters[P_KEY])

        if parameters[P_DATE_PRESET].valueAsText == "Anpassat":
            if not parameters[P_START].value and not parameters[P_END].value:
                parameters[P_DATE_PRESET].setErrorMessage(
                    "Ange Från och/eller Till när tidsperioden är Anpassat.")

        start = _parse_date(parameters[P_START].value)
        end = _parse_date(parameters[P_END].value)
        if start and end and start > end:
            parameters[P_END].setErrorMessage("Till-datumet ligger före Från-datumet.")

        modified_from = _parse_date(parameters[P_MODIFIED_FROM].value)
        modified_to = _parse_date(parameters[P_MODIFIED_TO].value)
        if modified_from and modified_to and modified_from > modified_to:
            parameters[P_MODIFIED_TO].setErrorMessage(
                "Till-datumet ligger före Från-datumet.")

        if parameters[P_MAX_ACC].value is not None and parameters[P_MAX_ACC].value < 0:
            parameters[P_MAX_ACC].setErrorMessage(
                "Koordinatnoggrannheten kan inte vara negativ.")

        if parameters[P_MAX_RECORDS].value is not None and parameters[P_MAX_RECORDS].value < 1:
            parameters[P_MAX_RECORDS].setErrorMessage(
                "Max antal poster måste vara minst 1.")

        if parameters[P_AREA_NAMES].value and not parameters[P_AREA_TYPE].valueAsText:
            parameters[P_AREA_NAMES].setErrorMessage(
                "Välj en områdestyp först.")

        if parameters[P_AREA_TYPE].valueAsText and not parameters[P_AREA_NAMES].filter.list:
            parameters[P_AREA_TYPE].setWarningMessage(
                "Det finns ingen nedladdad lista för den här områdestypen. "
                "Kör verktyget Uppdatera referenslistor först.")

        if parameters[P_DELETE_PRESET].value and not parameters[P_PRESET].valueAsText:
            parameters[P_DELETE_PRESET].setErrorMessage(
                "Välj vilken förinställning som ska tas bort.")

        # En sökning helt utan avgränsning laddar ner hela databasen.
        taxon_filter = any([
            parameters[P_TAXON_IDS].valueAsText,
            parameters[P_REDLIST].value,
            parameters[P_TAXON_LISTS].value,
            parameters[P_INVASIVE].value,
        ])
        mode = _aoi_mode(parameters[P_AOI_MODE])
        if mode == AOI_EXTENT and not parameters[P_AOI_EXTENT].valueAsText:
            parameters[P_AOI_EXTENT].setErrorMessage("Ange en utbredning.")
        elif mode == AOI_POLYGONS and not _has_polygons(parameters[P_AOI]):
            parameters[P_AOI].setErrorMessage(
                "Rita minst en polygon i kartan eller välj ett polygonlager.")

        geo_filter = mode != AOI_NONE or bool(parameters[P_AREA_NAMES].value)
        if not taxon_filter and not geo_filter:
            parameters[P_OUT].setWarningMessage(
                "Sökningen saknar både art- och områdesavgränsning och kommer "
                "att matcha hela databasen. Lägg till ett filter eller sätt "
                "Max antal poster.")
        return

    # -- körning -------------------------------------------------------------

    def execute(self, parameters, messages):
        saved_overwrite = arcpy.env.overwriteOutput
        saved_sr = arcpy.env.outputCoordinateSystem
        arcpy.env.overwriteOutput = True
        error = None
        try:
            _run(parameters, messages)
        except ValueError as exc:
            # ExecuteError utanför except-blocket, annars skriver ramverket ut
            # hela den kedjade tracebacken (HTTPError, ValueError ...).
            error = str(exc)
        finally:
            arcpy.env.overwriteOutput = saved_overwrite
            arcpy.env.outputCoordinateSystem = saved_sr
            arcpy.ResetProgressor()
        if error:
            messages.addErrorMessage(error)
            raise arcpy.ExecuteError

    def postExecute(self, parameters):
        return


# =============================================================================
# Uppdatera referenslistor
# =============================================================================

class UppdateraReferenslistor:

    def __init__(self):
        self.label = "Uppdatera referenslistor"
        self.description = (
            "Hämtar områdesnamn från SOS API och sparar dem lokalt, så att "
            "områdesväljaren i Sök i Fynddata fungerar utan nätanrop. Län, "
            "kommun och provins är inbakade i verktyget och behöver bara "
            "uppdateras om de har ändrats. Övriga områdestyper måste hämtas "
            "en gång innan de går att använda."
        )
        self.canRunInBackground = False

    def getParameterInfo(self):
        api_key = arcpy.Parameter(
            displayName="API-nyckel (Ocp-Apim-Subscription-Key)",
            name="api_key", datatype="GPString", parameterType="Optional",
            direction="Input")

        area_types = arcpy.Parameter(
            displayName="Områdestyper att hämta", name="area_types",
            datatype="GPString", parameterType="Required", direction="Input",
            multiValue=True)
        area_types.filter.type = "ValueList"
        area_types.filter.list = _labels(AREA_TYPES)
        area_types.value = ";".join(["Län", "Kommun", "Provins", "Socken"])

        return [api_key, area_types]

    def isLicensed(self):
        return True

    def updateParameters(self, parameters):
        return

    def updateMessages(self, parameters):
        _check_api_key(parameters[0])
        return

    def execute(self, parameters, messages):
        api_key = _api_key(parameters[0])
        labels = _clean_multi(parameters[1])
        error = None
        try:
            arcpy.SetProgressor("step", "Hämtar områden...", 0, len(labels), 1)
            for index, label in enumerate(labels):
                code = _code_for(AREA_TYPES, label)
                if not code:
                    continue
                arcpy.SetProgressorLabel("Hämtar {}...".format(label))
                count = _download_areas(code, api_key)
                messages.addMessage("{}: {} områden sparade.".format(label, count))
                arcpy.SetProgressorPosition(index + 1)
            messages.addMessage("Listorna ligger i {}".format(CACHE_DIR))
        except ValueError as exc:
            error = str(exc)
        finally:
            arcpy.ResetProgressor()
        if error:
            messages.addErrorMessage(error)
            raise arcpy.ExecuteError

    def postExecute(self, parameters):
        return
