# ADR 0023: L'admin attiva il secondo fattore dal browser, con un link via mail

**Status**: Accepted
**Date**: 2026-11-27
**Deciders**: Angelo Leto

## Context

Con `require_mfa_for_admin` attivo (il default), un admin che non aveva
ancora attivato l'MFA riceveva da `/auth/login` un `403
mfa_enrolment_required` e nient'altro. Le rotte di attivazione
(`/api/mfa/setup`, `/api/mfa/activate`) chiedono un chiamante
autenticato, e `services.sessions.check_session` (ADR 0022 §5) rifiuta
ogni sessione admin che non ha mai mostrato un codice. La pagina che
attiva il codice era quindi irraggiungibile proprio per chi ne aveva
bisogno. L'unica uscita era il comando di un operatore,
`bvphoenix-admin mfa-bootstrap`, oppure spegnere l'obbligo per tutti.
L'audit di accesso del 2026-11-27 (nota Mycelium d3e92c16, punto 5) lo
riporta come uno dei modi in cui una persona resta fuori.

## Decision

**La password giusta manda un link, non apre una sessione. Il link apre
una sessione che sa fare una cosa sola.**

1. `/auth/login`, per un admin senza MFA mentre l'obbligo è attivo,
   risponde `403 mfa_enrolment_required` con
   `enrolment_link_sent: true` e manda all'indirizzo dell'account un link
   monouso di 15 minuti (`mfa_enrolment_tokens`, solo l'hash). Al
   massimo un link ogni 5 minuti per account, comunque la password venga
   ridigitata.
2. Il link porta a `/mfa-enrol`, che lo spende **al clic**, non al
   caricamento: gli scanner delle mail aziendali aprono i link prima
   della persona (lo stesso motivo per cui `/verify-email` è diventato
   idempotente). `POST /api/auth/mfa-enrolment` apre una sessione
   `purpose = 'mfa_enrolment'` (migrazione 0052): 15 minuti, mai fatta
   slittare, mai `mfa_satisfied` (un CHECK lo impedisce).
3. Quella sessione è **negata per default**: in `auth.deps` non si
   risolve in un utente, quindi ogni rotta la vede anonima, e
   `optional_user` risponde `403 mfa_enrolment_required`. La accetta solo
   la dipendenza `require_user_or_enrolment`, usata da `/auth/me`,
   `/auth/logout`, `/mfa/status`, `/mfa/setup` e `/mfa/activate`.
   Dimenticare di proteggere una rotta non può aprirla a chi ha soltanto
   la password.
4. `/mfa/activate` sulla sessione di attivazione la revoca
   (`mfa_enrolled`) e apre una sessione ordinaria con `mfa_satisfied`,
   perché un codice è appena stato mostrato. L'admin entra senza un
   secondo login.

Le tre rotte che fanno entrare qualcuno (`/auth/login`,
`/auth/login-mfa`, `/share-sessions/attach`) passano tutte da
`auth.password_login.sign_in`, che decide password, secondo fattore e
caso "solo attivazione" in un unico punto. Prima le copie erano tre.

### Scartato: la sessione di attivazione sulla sola password

È la forma più comune: il primo dispositivo che arriva viene accettato
(TOFU). Qui renderebbe la password **più** potente di oggi. Con l'obbligo
attivo, la sola password di un admin non ancora attivato oggi non apre
niente. Con il TOFU, chi l'avesse rubata registrerebbe il proprio
autenticatore e diventerebbe quell'admin. Una mail di avviso dopo
l'attivazione renderebbe il furto visibile, ma solo dopo che è avvenuto.
Il link chiede password e casella di posta, cioè le due cose con cui
l'account è stato verificato. Costa una mail, una volta nella vita di un
admin.

## Consequences

- Un admin nuovo si attiva da solo dal browser. `mfa-bootstrap` resta
  per il primo admin di un'installazione senza posta configurata.
- Senza un relay SMTP funzionante l'attivazione dal browser non
  funziona. Il fallimento si vede: la consegna resta nel ledger
  `email_deliveries` con `purpose = 'mfa_enrolment'` e un solo
  tentativo, perché un link di 15 minuti non sopravvive al backoff del
  ledger.
- Il callback OIDC deve applicare la stessa regola: per un admin senza
  MFA, il link invece di una sessione. Un IdP esterno prova le sue
  credenziali, non la casella, e non è il secondo fattore di questa
  piattaforma. Al momento di questo ADR il callback rifiuta quel caso
  (`oidc_error=mfa_enrolment_required`), che è sicuro. Il passaggio al
  link è il lavoro successivo sul callback (task Mycelium b56ad0ec).

### Non coperto

- Un utente con MFA che entra via OIDC non mostra il codice. Il callback
  per ora lo rifiuta (`oidc_error=mfa_use_password`). Un challenge
  richiederebbe un altro `purpose` (`mfa_challenge`) e una rotta che
  accetti il codice su quella sessione.
- Il testo della mail è solo in inglese, come quello di verifica e di
  reset. Localizzare le mail transazionali è un lavoro unico per tutte e
  tre.
