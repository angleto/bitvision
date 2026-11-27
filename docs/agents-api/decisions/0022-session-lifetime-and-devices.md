# ADR 0022: Durata della sessione scelta dall'utente, e sessioni come oggetti revocabili

**Status**: Accepted
**Date**: 2026-09-04
**Deciders**: Angelo Leto

## Context

Il cookie di sessione durava dodici ore
(`BVP_JWT_EXPIRES_SECONDS: "43200"` in produzione) e nient'altro: la
PWA installata chiedeva la password una volta al giorno. Per un
fascicolo che si consulta dal telefono, quello non è un dettaglio di
comodità, è la differenza fra un'app e un segnalibro.

La mossa ovvia, alzare quel numero, è quella sbagliata. Il cookie era
una credenziale al portatore senza nome, senza elenco e senza modo di
essere spenta: allungarla la rende peggiore, non migliore. Prima di
questa release l'unica proprietà di sicurezza della sessione era la sua
scadenza breve.

Due fatti del codice hanno cambiato l'analisi, ed entrambi sono stati
verificati e non dedotti:

* `auth/deps.py::_resolve_credential` **rilegge la riga `users` a ogni
  richiesta**. `is_admin` e `is_active` non sono mai stantii in un token
  lungo, quindi l'obiezione "una sessione lunga congela i permessi" non
  si applica a quei due campi.
* La revoca per `jti` esiste già (ADR 0016) ed è verificata a ogni
  richiesta. Mancava però qualcosa che rendesse quella revoca
  *utilizzabile*: nessuno conosce il `jti` del proprio telefono.

## Decision

**La sessione diventa una riga che si può guardare e cancellare, e la
sua durata è una scelta dell'account.**

### 1. `user_sessions`, indicizzata dal claim `sid`

Non dal `jti`. Le due cose hanno cardinalità diversa: `jti` identifica
*un token*, ruota quando il cookie viene rinnovato ed è la chiave su cui
`revoked_tokens` lavora; `sid` identifica *l'accesso* ed è quello che
l'utente indica in un elenco. Condividere un solo campo significherebbe
o un elenco che diventa stantio, o una revoca per token che smette di
voler dire qualcosa.

### 2. Tre policy, insieme chiuso

`standard` (12h), `extended` (30 giorni, che ripartono all'uso),
`persistent` (non decade per inutilizzo). Il default passa a `extended`
per tutti: le dodici ore erano il difetto, non una linea di base da
conservare.

**Scartato**: secondi liberi. La domanda a cui una persona risponde è
"questo dispositivo deve restare connesso", non "quanti secondi", e un
insieme chiuso è l'unica forma che può avere un'impostazione di
sicurezza senza un intervallo di valori su cui nessuno ha ragionato.

### 3. "Non scade" non vuol dire "senza scadenza"

Ogni riga porta `hard_expires_at` NOT NULL, anche `persistent`. 400
giorni, che è dove i browser troncano la vita di un cookie
(RFC 6265bis §5.5): un numero più grande sarebbe una promessa che il
browser non mantiene. Uno stato "nessuna scadenza" non è
rappresentabile, e un CHECK dice che `persistent` è esattamente la
policy senza `idle_expires_at`.

### 4. Il token è sempre più corto della sessione

`issue_access_token` guadagna `ttl_seconds`; il TTL effettivo è il
minore fra un tetto fisso (30 giorni) e le scadenze della sessione. Un
cookie rubato muore da solo anche su una sessione `persistent`, mentre
quello del proprietario viene rinnovato mentre usa l'app. La riga
revocabile serve a chiudere un furto *scoperto*; il tetto sul token
serve a quello che non lo è.

### 5. Due clamp valutati a ogni richiesta, non al login

* **Indirizzo non verificato → `standard`**, qualunque cosa dica
  l'impostazione. `_perform_claim` crea un account con
  `email_verified_at` NULL e gli consegna una sessione, saltando un gate
  che `/auth/login` applica; oggi quel bypass muore in dodici ore, e
  senza il clamp una policy lunga lo renderebbe permanente. Si scioglie
  da solo quando la casella è provata.
* **Sessione admin che non ha mai mostrato il secondo fattore →
  rifiutata**, finché `require_mfa_for_admin` è attivo. `is_admin` è
  mutabile dopo la creazione della sessione, quindi non può essere un
  controllo al mint: promuovere qualcuno gli consegnerebbe altrimenti
  una sessione admin che non ha mai visto un codice TOTP e mai lo
  vedrà. `user_sessions.mfa_satisfied` è marcato solo da
  `/auth/login-mfa`, e la promozione ad admin chiude le sessioni
  esistenti.

**Non scartato ma corretto rispetto alla review**: un admin *può* avere
una sessione lunga. Il requisito è che il secondo fattore sia
esercitato, non che gli admin non possano restare connessi; una sessione
nata dal percorso MFA lo soddisfa per quel dispositivo.

### 6. L'amministratore può impostarla per altri

Richiesto esplicitamente: su questa piattaforma chi gestisce un
fascicolo spesso non è chi lo legge. Registrato in
`users.session_policy_set_by_admin_subject_id` e mostrato al titolare
nella sua pagina impostazioni, perché un terzo che allunga l'accesso al
tuo fascicolo è una cosa che ti viene detta. Il titolare può sempre
cambiarla, e farlo azzera la nota.

### 7. Tutto ciò che deve chiudere una sessione, la chiude

Reset password, cancellazione GDPR, promozione ad admin, logout. Il
logout in particolare prima si limitava a cancellare il cookie: il token
restava valido fino alla scadenza naturale, il che era sopportabile
finché ogni token moriva in dodici ore.

## Consequences

- L'app installata smette di chiedere la password ogni giorno.
- `/settings/sessions` elenca i dispositivi connessi e ne chiude uno o
  tutti gli altri. "Disconnetti gli altri" risparmia di proposito il
  dispositivo da cui si guarda: il pulsante esiste per "ho perso il
  telefono", e rispondere disconnettendo anche chi lo preme costerebbe
  un login per confermare di essere al sicuro.
- Cambiare la policy vale per gli accessi successivi; le sessioni già
  aperte tengono le scadenze ricevute. Accorciare non lascia nessuno a
  piedi a metà, allungare non estende retroattivamente una sessione che
  qualcun altro sta tenendo.

### Difetti pre-esistenti corretti perché erano nei file toccati

Trovati durante la review di questo lavoro e verificati uno per uno,
non su parola:

1. **`_require_session_token` accettava qualunque JWT valido** come
   prova che la password di un link condiviso fosse stata superata
   (`api/sharing.py`): chiunque potesse autenticarsi, o avesse un token
   revocato, aggirava il gate sui due endpoint di download. Ora il token
   deve riferirsi *a quel link* (`share_link_id`) oppure appartenere a
   un account che possiede già il grant, e la revoca viene verificata.
2. **Il token del destinatario di un link durava 12 ore mentre gliene
   venivano dichiarate 1**: `expires_in = 3600` governava il cookie,
   `issue_access_token` cablava `jwt_expires_seconds` per l'`exp`. Il
   parametro `ttl_seconds` chiude la discrepanza, e un guard nell'issuer
   impedisce a qualunque token che porti un grant, un link o il subject
   PUBLIC di ricevere una vita lunga.
3. **`Secure` sul cookie di sessione era dedotto da
   `request.url.scheme`**, che dietro il proxy di produzione non è un
   fatto sulla connessione dell'utente: uvicorn riscrive lo schema da
   `X-Forwarded-Proto` solo se il peer è in `forwarded_allow_ips`
   (default `127.0.0.1`), Traefik arriva da un IP di pod, e il backend
   parte senza `--forwarded-allow-ips`. Ora è dichiarato: sicuro ovunque
   tranne in sviluppo. Il test che copriva questa riga passava perché
   sintetizzava uno schema https che la richiesta reale non aveva.

### Trovati nella verifica prima del commit (2026-11-27)

Misurati con test che falliscono senza la correzione:

4. **Il cookie non veniva mai riemesso.** `touch_session` spostava
   `idle_expires_at` nel DB, ma il token conservava l'`exp` del login:
   una sessione `extended` usata ogni giorno finiva comunque al
   trentesimo giorno, con una riga che la considerava valida. Ora uno
   slittamento (al più uno all'ora) riemette il cookie con lo stesso
   `sid`, un `jti` nuovo e la vita limitata da §4; la decisione è in
   `auth/deps.py`, la scrittura in `middleware/session_renewal.py`.
   Solo per la credenziale arrivata dal cookie (chi manda
   `Authorization: Bearer` tiene la sua copia), mai su una risposta che
   imposta già il cookie (logout) né su un 401/403.
5. **La password chiesta per allungare la sessione era un oracolo senza
   limiti** per chi aveva rubato il cookie, cioè proprio per chi il
   controllo doveva fermare: `PUT /me/session-policy` usava
   `verify_password` senza rate limit né lockout. Ora passa da
   `auth.password_login.confirm_password`, lo stesso lockout di
   `/auth/login` (i tentativi si sommano), più il budget di 5/min.
6. **La pagina non chiedeva mai la password**, quindi dall'interfaccia
   una sessione non si poteva allungare. Ora la chiede quando il backend
   risponde `password_required`, e traduce password errata e blocco.

### Cosa questa decisione non copre

- **`sid` non è nella require-list di `decode_token`.** Non può
  esserlo nella stessa release: i token già in circolazione non lo
  portano e renderlo obbligatorio disconnetterebbe tutti al deploy. Il
  gate tratta un token senza `sid` come pre-migrazione e lo lascia
  vivere fino alla sua scadenza. **Renderlo obbligatorio è un secondo
  cambiamento, da fare quando quei token sono tutti scaduti**, ed è
  scritto qui perché non venga dimenticato.
- **Il login OIDC non passa dalle sessioni** perché non passa nemmeno
  dal cookie: `auth/oidc.py` reindirizza a `/auth/callback#access_token=`
  e quella pagina non esiste nel frontend dal passaggio ai cookie del
  2026-05-21. È rotto indipendentemente da questo lavoro; se torna in
  scope deve aprire una sessione come tutti gli altri.
- **Origine del client e budget di login: risolto il 2026-11-27.**
  Questa nota diceva che il rate limiter si fidava di
  `X-Forwarded-For`. Era vero per `client_ip()` (primo hop, scritto dal
  client), non per slowapi, che contava l'indirizzo del pod Traefik e
  quindi aveva un solo budget per tutto il sito. Ora l'origine si decide
  in `middleware/client_origin.py`, `/login-mfa` ha lo stesso budget e
  lockout di `/login`, e Traefik non si fida più dell'header in arrivo.
  Vedi `docs/security-rate-limiting.md`.
- **Nessun cleanup pianificato** per `user_sessions` né per
  `revoked_tokens`: la scadenza è applicata in lettura, quindi nessuna
  riga scaduta è utilizzabile, ma le tabelle crescono. Va aggiunto uno
  sweep.
- **Nessuna notifica al mint di una nuova sessione.** La review la
  chiedeva come compensazione al fatto che una sessione lunga toglie la
  morte naturale come rilevatore di furto. È l'aggiunta di maggior
  valore rimasta, e il ledger di consegna (`email_deliveries`) esiste
  già per farla.
