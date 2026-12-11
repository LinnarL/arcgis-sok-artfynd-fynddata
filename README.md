# Sök artfynd i Fynddata

ArcGIS Pro-verktygslåda som söker i SLU Artdatabankens Species Observation System (SOS) och
skriver resultatet till en punkt-featureklass. Sökfiltren följer webbapplikationen
[Fynddata](https://fynddata.artdatabanken.se) och är grupperade som dess flikar: Taxa, Tid,
Geografi, Fyndegenskaper och Dataset.

## Krav

- ArcGIS Pro 3.x. Utvecklad och testad mot 3.6 med Python 3.13.
- Inga andra bibliotek än `arcpy` och standardbiblioteket.
- En API-nyckel till Species Observation System, hämtas på
  [api-portal.artdatabanken.se](https://api-portal.artdatabanken.se/).

## API-nyckel

Om du vill slippa lägga in din API-nyckel varje gång, så kan du lämna parametern API-nyckel tom och lägg nyckeln i miljövariabeln `ARTDATABANKEN_API_KEY`
i stället. En nyckel som skrivs i dialogen sparas i projektets geoprocessing-historik och
följer med när projektet delas. Sätt variabeln en gång i en kommandotolk och starta sedan om
ArcGIS Pro, som bara läser miljövariabler när programmet startar:

```
setx ARTDATABANKEN_API_KEY "din-nyckel"
```

Ett värde i parametern går före miljövariabeln. Finns ingen av dem visar dialogen ett fel.

## Lägga till i ArcGIS Pro

Katalogfönstret, högerklicka på Toolboxes, Add Toolbox, och peka ut `SokArtfyndFynddata.pyt`.

## Verktyg

### Sök i Fynddata

Kör sökningen och skapar featureklassen. Parametrarna är grupperade i kategorier.

| Kategori | Parameter | Kommentar |
| --- | --- | --- |
| | Utdata featureklass | Punktlager, skrivs över om det finns |
| | API-nyckel | Tomt ger miljövariabeln `ARTDATABANKEN_API_KEY`, se ovan |
| Förinställningar | Använd förinställning | Läser in sparade inställningar |
| Förinställningar | Spara inställningarna som | Sparar allt utom utdata och API-nyckel |
| Förinställningar | Ta bort vald förinställning | |
| 1. Taxa | Taxa (artnamn eller taxon-id) | Namn och id blandat, avgränsade med komma, semikolon eller radbrytning, se nedan |
| 1. Taxa | Inkludera underliggande taxa | |
| 1. Taxa | Inkludera endast arter | |
| 1. Taxa | Rödlistekategorier | RE, CR, EN, VU, NT, DD, LC, NA, NE |
| 1. Taxa | Artlistor | Fridlysta, signalarter, främmande arter, risklista, direktivbilagor, ÅGP, naturvårdsarter |
| 1. Taxa | Artlistornas roll | Komplettera urvalet (Merge) eller begränsa det (Filter) |
| 1. Taxa | Endast främmande arter i Sverige | |
| 2. Tid | Tidsperiod | Alla år, innevarande, föregående, senaste 5, senaste 25, anpassat |
| 2. Tid | Från och Till | Aktiva när tidsperioden är Anpassat |
| 2. Tid | Hur perioden jämförs | Förvalt helt inom perioden. Överlappande motsvarar Inkludera periodfynd |
| 2. Tid | Tid på dygnet | Morgon, förmiddag, eftermiddag, kväll |
| 2. Tid | Registrerad/ändrad från och till | Filtrerar på när fyndet registrerades, inte när det observerades |
| 3. Geografi | Avgränsa området med | Ingen polygon eller utbredning (förval), Polygoner eller Utbredning |
| 3. Geografi | Polygoner | Polygonlager (urval respekteras) eller polygoner ritade i kartan. Aktiv vid Polygoner |
| 3. Geografi | Utbredning | Kartvyns utbredning, ett lagers utbredning, ritad rektangel eller koordinater. Aktiv vid Utbredning |
| 3. Geografi | Områdestyp och Områden | Län, kommun, provins, socken, vattenområde med flera |
| 3. Geografi | Ta hänsyn till fyndets noggrannhet | Tar med fynd vars osäkerhetsradie når in i området |
| 3. Geografi | Inkludera fynd utanför Sverige | Förvalt ja |
| 4. Fyndegenskaper | Max koordinatnoggrannhet (m) | |
| 4. Fyndegenskaper | Förekomst | Observerad, ej observerad, eller båda |
| 4. Fyndegenskaper | Ej återfunna fynd | |
| 4. Fyndegenskaper | Artbestämning | Förvalt endast säker. Ingen filtrering motsvarar Inkludera osäker artbestämning |
| 4. Fyndegenskaper | Verifieringsstatus | |
| 4. Fyndegenskaper | Lägsta häckningskriterium | Endast fåglar i Artportalen. Tar med valt kriterium och alla säkrare |
| 5. Dataset | Dataset | 26 valbara källor, förvalt alla utom Biologg och Riksskogstaxeringen upphört stickprov |
| 6. Utdata | Koordinatsystem | Tomt ger SWEREF99TM |
| 6. Utdata | Max antal poster | Tomt ger alla träffar |

Geografin är frivillig. Polygoner eller utbredning kan kombineras med områdesval, och då måste
ett fynd ligga i båda. Utan någon avgränsning alls matchar sökningen hela databasen, och
verktyget varnar för det i dialogen.

Polygoner och utbredning skickas till SOS som polygoner i WGS84. Hål i polygoner följer med som
hål. En utbredning förtätas till 16 punkter per sida innan den projiceras, så att rektangeln
behåller sin form. Inskrivna koordinater har inget eget koordinatsystem och tolkas i den aktiva
kartans system, eller i SWEREF 99 TM när verktyget körs utan karta. Kommer utbredningen från ett
lager används lagrets system. Vilket som användes, och sökområdets hörn och omslutande rektangel
i WGS84, skrivs i meddelandena. Ett polygonlager utan koordinatsystem avbryter körningen i
stället för att söka på fel plats.

Från skript accepteras även den äldre etiketten `Polygoner i ett lager` för Polygoner.

Taxa anges som artnamn, Dyntaxa-id eller båda blandat, till exempel
`utter, Pulsatilla sp., 100084`. Svenska och vetenskapliga namn och synonymer fungerar, med
eller utan auktor, och ett namn på `sp.` ger släktet. Namnen slås upp i Dyntaxa när verktyget
körs, med samma API-nyckel (SOS-nyckeln fungerar mot Dyntaxa), och varje träff skrivs i
meddelandena. Ett felstavat namn får närmaste träff om den är minst 85 % lik och inget annat
taxon ligger lika nära, och ger då en varning (`backsipa -> Pulsatilla vulgaris (backsippa)`).
Ett namn som matchar flera taxa eller inget alls stoppar körningen, så att sökningen aldrig
tyst saknar ett taxon; ange då taxon-id. Blanksteg avgränsar inte längre namn, men en rad med
bara id (`100077 100084`) tolkas som förut.

### Uppdatera referenslistor

Hämtar områdesnamn från API:et och sparar dem lokalt under
`%LOCALAPPDATA%\ArcGIS Fynddata\cache`. Län, kommun och provins ligger inbakade i verktyget
och fungerar direkt. Övriga områdestyper, till exempel socken och vattenområde, måste hämtas
en gång innan de går att välja. Verktyget varnar i dialogen när en lista saknas.

## Förinställningar

En förinställning är en JSON-fil i `%LOCALAPPDATA%\ArcGIS Fynddata\presets`. Den omfattar alla
sökparametrar men aldrig utdata eller API-nyckeln. Filerna går att kopiera mellan datorer.

Ritade polygoner och valt polygonlager sparas inte. Valet av avgränsning och en utbredning
sparas, utbredningen med sitt koordinatsystem.

## Om datakällan

- Verktyget använder `POST /Observations/Count` för antalet träffar och
  `POST /Observations/SearchByCursor` för att hämta dem. Cursor-varianten har ingen övre gräns,
  till skillnad från `/Observations/Search` som bara klarar `skip + take <= 50 000`.
- **Skyddade fynd kommer inte med.** De kräver personlig inloggning med behörighet i Artportalen.
  Med enbart en API-nyckel returneras det publika urvalet. Fynd med diffuserad koordinat märks
  i kolumnen `diffuserad`.
- Följande filter i Fynddata saknas här, för att de ligger i SOS interna API och inte går att nå
  med en API-nyckel: aktiviteter, ospontan, IAS-åtgärder och sök på period över flera år.
  Häckningskriterier för fåglar finns däremot, som Lägsta häckningskriterium.
- Områdesnamn är inte unika. 187 socknar och 857 skyddade naturområden delar namn med minst ett
  annat område. Sådana namn visas med sitt featureId inom parentes, till exempel
  `Bälinge (212)` och `Bälinge (3071)`, som ligger i Uppsala respektive Västra Götaland.

## Jämfört med Fynddata

Förvalen är desamma som i en ny sökning i Fynddata, så samma sökning ger samma antal fynd.
Kontrollerat 2026-10-12 mot Fynddata 1.33.1 med rollen Privatperson, genom att läsa det
sökfilter Fynddata skickar till SOS och jämföra antalet träffar:

| Sökning | Fynddata | Verktyget |
| --- | --- | --- |
| Akut hotad (CR), Uppsala kommun, alla år | 2 357 | 2 357 |
| Akut hotad (CR), Uppsala kommun, 2023 | 196 | 196 |
| Orkidéväxter, Uppsala län, 2023, med periodfynd | 3 267 | 3 267 |

Det som kan skilja:

- **Skyddade fynd.** Fynddata visar de skyddade fynd din roll ger behörighet till, och för
  rollen Privatperson dina egna. Verktyget får bara det publika urvalet. Har du en roll med
  behörighet till skyddade fynd blir Fynddatas antal större.
- **Taxon-id som klistras in.** I Fynddata söks ett inklistrat taxon-id utan underliggande
  taxa, medan ett taxon som väljs i sökrutan tar med dem. Verktygets Inkludera underliggande
  taxa är förvalt ja och motsvarar alltså sökrutan. Kryssa ur den för att få samma resultat
  som ett inklistrat id.
- Filter som bara finns i Fynddata, se ovan.

## Utdata

Featureklassen får 57 attributfält, bland annat taxonuppgifter, rödlistekategori, datum,
koordinater i både SWEREF99TM och WGS84, administrativ tillhörighet, observatör, verifierings
status, direktivbilagor och länk till fyndet. Punkterna byggs från fyndets WGS84-koordinat och
projiceras till det valda koordinatsystemet. Fynd utan koordinat hoppas över, och antalet
rapporteras som en varning.

Ligger utdata på en nätverksresurs (UNC-sökväg eller mappad nätverksenhet) byggs
featureklassen först lokalt, i `scratchGDB` eller i en temporär geodatabas om Scratch
Workspace också ligger på nätverket, och kopieras sedan dit i ett steg. På en filserver kostar
varje schemaändring i en geodatabas ungefär lika lång tid oavsett storlek, uppmätt 16-27 s,
så att lägga till fälten ett i taget direkt på servern tog 13 minuter. Nu tar samma steg
ungefär 20 s, eller ungefär 50 s när en befintlig featureklass skrivs över.

En geodatabas rekommenderas. En shapefile byggs också först i en lokal geodatabas och skrivs
sedan med Export Features, som ArcGIS gör vid export till shapefile: fältnamnen kortas till 10
tecken, ett saknat textvärde blir ett blanksteg och ett saknat tal blir 0 (en shapefile har inga
tomma värden i sådana fält), saknade datum förblir tomma, och text längre än 254 byte kortas.
Verktyget varnar för varje fält där text kortades.

## Licens

Data från SOS omfattas av SLU Artdatabankens villkor. Se
[artfakta.se/metadata/dataset-artobservationer](https://artfakta.se/metadata/dataset-artobservationer).
