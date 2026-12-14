#!/usr/bin/env python3
"""NAS dashboard : tuiles pour ouvrir ses applications + lecteur de logs.

- Onglet « Applications » : une tuile par app (port, port/chemin ou URL), avec
  l'état du conteneur associé. Ajout / modification / suppression depuis la
  page, et bouton « Détecter » qui liste les conteneurs ayant un port publié.
- Onglet « Logs » : fichiers sous RACINE et sortie des conteneurs Docker.

Python 3 seul, aucune dépendance. Voir README.md pour l'installation.
"""
import html
import http.client
import http.server
import json
import os
import re
import socket
import threading
import urllib.parse

RACINE = os.path.realpath(os.environ.get("RACINE", "/data"))
CONFIG = os.environ.get("CONFIG", os.path.join(RACINE, "logs-web.json"))
APPS = os.environ.get("APPS", os.path.join(os.path.dirname(CONFIG), "apps.json"))
PORT = int(os.environ.get("PORT", "8899"))
NOM_NAS = os.environ.get("NOM_NAS", "NAS")
DOCKER_SOCK = os.environ.get("DOCKER_SOCK", "/var/run/docker.sock")
MAX_LIGNES = 20000

DEFAUT_LOGS = [
    {"nom": "Choix du VPN", "type": "fichier", "source": "choisir-vpn.log"},
    {"nom": "gluetun", "type": "docker", "source": "gluetun"},
]
DEFAUT_APPS = [
    {"nom": "DSM", "icone": "🗄️", "url": "5000", "conteneur": ""},
    {"nom": "Synology Photos", "icone": "📷", "url": "5000/photo", "conteneur": ""},
]
NOM_CONTENEUR = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
verrou = threading.Lock()


# ---------- listes enregistrées ----------
def lire(fichier, defaut):
    try:
        with open(fichier, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return [dict(x) for x in defaut]


def ecrire(fichier, data):
    tmp = fichier + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, fichier)


def valider_log(d):
    nom, type_, source = (str(d.get(k, "")).strip() for k in ("nom", "type", "source"))
    if not nom or not source or type_ not in ("fichier", "docker"):
        raise ValueError("Nom, type et source sont obligatoires")
    if type_ == "docker" and not NOM_CONTENEUR.match(source):
        raise ValueError("Nom de conteneur invalide")
    if type_ == "fichier" and not chemin_sur(source):
        raise ValueError(f"Le fichier doit être dans {RACINE}")
    return {"nom": nom[:60], "type": type_, "source": source}


def valider_app(d):
    nom = str(d.get("nom", "")).strip()[:40]
    url = str(d.get("url", "")).strip()
    icone = str(d.get("icone", "")).strip()[:8] or "🔗"
    cont = str(d.get("conteneur", "")).strip()
    if not nom:
        raise ValueError("Le nom est obligatoire")
    if not (re.fullmatch(r"\d{1,5}(/\S*)?", url) or re.match(r"https?://\S+$", url, re.I)):
        raise ValueError("Adresse : un port (8411), un port + chemin (5000/photo) ou une URL http(s)://…")
    if cont and not NOM_CONTENEUR.match(cont):
        raise ValueError("Nom de conteneur invalide")
    return {"nom": nom, "icone": icone, "url": url, "conteneur": cont}


# ---------- lecture des logs ----------
def chemin_sur(source):
    """Chemin absolu sous RACINE, ou None si on essaie d'en sortir."""
    p = os.path.realpath(os.path.join(RACINE, source))
    return p if p == RACINE or p.startswith(RACINE + os.sep) else None


def fin_fichier(chemin, n):
    """Les n dernières lignes d'un fichier, sans tout charger."""
    with open(chemin, "rb") as f:
        f.seek(0, os.SEEK_END)
        taille = pos = f.tell()
        bloc, data = 65536, b""
        while pos > 0 and data.count(b"\n") <= n:
            lu = min(bloc, pos)
            pos -= lu
            f.seek(pos)
            data = f.read(lu) + data
    lignes = data.decode("utf-8", "replace").splitlines()[-n:]
    return "\n".join(lignes), taille, os.path.getmtime(chemin)


class ConnexionUnix(http.client.HTTPConnection):
    def __init__(self, chemin):
        super().__init__("localhost", timeout=10)
        self.chemin = chemin

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(10)
        s.connect(self.chemin)
        self.sock = s


def docker_get(url):
    if not os.path.exists(DOCKER_SOCK):
        raise RuntimeError("Socket Docker non monté : ajoute -v /var/run/docker.sock:/var/run/docker.sock:ro")
    c = ConnexionUnix(DOCKER_SOCK)
    try:
        c.request("GET", url)
        r = c.getresponse()
        corps = r.read()
        if r.status != 200:
            raise RuntimeError(f"Docker a répondu {r.status} : {corps[:200].decode('utf-8', 'replace')}")
        return corps
    finally:
        c.close()


def demultiplexer(brut):
    """Les logs Docker (sans TTY) sont découpés en trames de 8 octets d'en-tête."""
    sortie, i = [], 0
    while i + 8 <= len(brut) and brut[i] in (0, 1, 2) and brut[i + 1:i + 4] == b"\0\0\0":
        taille = int.from_bytes(brut[i + 4:i + 8], "big")
        sortie.append(brut[i + 8:i + 8 + taille])
        i += 8 + taille
    if i == 0:  # conteneur avec TTY : flux brut
        return brut
    return b"".join(sortie) + brut[i:]


def logs_docker(nom, n):
    if not NOM_CONTENEUR.match(nom):
        raise ValueError("Nom de conteneur invalide")
    brut = docker_get(f"/containers/{urllib.parse.quote(nom)}/logs?stdout=1&stderr=1&timestamps=1&tail={n}")
    return demultiplexer(brut).decode("utf-8", "replace")


def conteneurs():
    """[{nom, etat, statut, image, ports}] ; liste vide si Docker n'est pas joignable."""
    try:
        data = json.loads(docker_get("/containers/json?all=1"))
    except Exception:
        return []
    res = []
    for c in data:
        ports = sorted({p["PublicPort"] for p in c.get("Ports", []) if p.get("PublicPort")})
        res.append({
            "nom": (c.get("Names") or ["/?"])[0].lstrip("/"),
            "etat": c.get("State", ""),
            "statut": c.get("Status", ""),
            "image": c.get("Image", ""),
            "ports": ports,
        })
    return sorted(res, key=lambda x: x["nom"].lower())


def fichiers_log():
    trouves = []
    for dossier, sous, noms in os.walk(RACINE):
        sous[:] = [d for d in sous if not d.startswith((".", "@", "#"))]
        if dossier.count(os.sep) - RACINE.count(os.sep) > 3:
            sous[:] = []
        for n in noms:
            if n.endswith((".log", ".txt", ".out")) or ".log." in n:
                trouves.append(os.path.relpath(os.path.join(dossier, n), RACINE))
    return sorted(trouves)[:500]


def lire_log(src, n):
    if src["type"] == "docker":
        return {"texte": ANSI.sub("", logs_docker(src["source"], n))}
    chemin = chemin_sur(src["source"])
    if not chemin:
        raise ValueError(f"Chemin hors de {RACINE}")
    if not os.path.isfile(chemin):
        raise FileNotFoundError(f"Fichier introuvable : {src['source']} (pas encore créé ?)")
    texte, taille, modif = fin_fichier(chemin, n)
    return {"texte": ANSI.sub("", texte), "taille": taille, "modifie": modif}


# ---------- serveur ----------
LISTES = {"sources": (lambda: CONFIG, DEFAUT_LOGS, valider_log),
          "apps": (lambda: APPS, DEFAUT_APPS, valider_app)}


class Gestion(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def envoyer(self, code, corps, type_="application/json; charset=utf-8"):
        if not isinstance(corps, bytes):
            corps = json.dumps(corps, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", type_)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(corps)))
        self.end_headers()
        self.wfile.write(corps)

    def corps_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n < 100000 else {}

    def route(self):
        """('/api/<liste>[/<i>[/<action>]]') -> (liste, i, action) ou None."""
        m = re.fullmatch(r"/api/(sources|apps)(?:/(\d+)(?:/(gauche))?)?", urllib.parse.urlparse(self.path).path)
        return (m.group(1), int(m.group(2)) if m.group(2) else None, m.group(3)) if m else None

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            return self.envoyer(200, PAGE.replace("{{NOM}}", html.escape(NOM_NAS)).encode(), "text/html; charset=utf-8")
        r = self.route()
        if r and r[1] is None:
            fichier, defaut, _ = LISTES[r[0]]
            return self.envoyer(200, lire(fichier(), defaut))
        if u.path == "/api/conteneurs":
            return self.envoyer(200, conteneurs())
        if u.path == "/api/suggestions":
            return self.envoyer(200, {"fichiers": fichiers_log(), "conteneurs": [c["nom"] for c in conteneurs()]})
        if u.path == "/api/log":
            try:
                n = max(10, min(MAX_LIGNES, int(q.get("lignes", ["500"])[0])))
                if "conteneur" in q:
                    src = {"type": "docker", "source": q["conteneur"][0]}
                else:
                    src = lire(CONFIG, DEFAUT_LOGS)[int(q.get("i", ["0"])[0])]
                return self.envoyer(200, lire_log(src, n))
            except Exception as e:
                return self.envoyer(200, {"erreur": str(e)})
        self.envoyer(404, {"erreur": "introuvable"})

    def modifier(self, action):
        r = self.route()
        if not r:
            return self.envoyer(404, {"erreur": "introuvable"})
        nom, i, sous = r
        fichier, defaut, valider = LISTES[nom]
        try:
            with verrou:
                liste = lire(fichier(), defaut)
                if action == "POST" and i is None:
                    liste.append(valider(self.corps_json()))
                elif i is None or i >= len(liste):
                    raise ValueError("Élément introuvable")
                elif action == "POST" and sous == "gauche":
                    if i > 0:
                        liste[i - 1], liste[i] = liste[i], liste[i - 1]
                elif action == "PUT":
                    liste[i] = valider(self.corps_json())
                elif action == "DELETE":
                    liste.pop(i)
                else:
                    raise ValueError("Action inconnue")
                ecrire(fichier(), liste)
            self.envoyer(200, liste)
        except Exception as e:
            self.envoyer(400, {"erreur": str(e)})

    def do_POST(self):
        self.modifier("POST")

    def do_PUT(self):
        self.modifier("PUT")

    def do_DELETE(self):
        self.modifier("DELETE")


PAGE = r"""<!DOCTYPE html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{NOM}}</title>
<style>
:root{--bg:#111418;--pan:#1a1f25;--bord:#2a313a;--txt:#d7dde4;--doux:#8a96a3;--acc:#4ea1ff;--rouge:#ff6b6b;--jaune:#f2c94c;--vert:#5fd38d}
*{box-sizing:border-box}html,body{height:100%}
body{margin:0;font:14px system-ui,sans-serif;background:var(--bg);color:var(--txt);display:flex;flex-direction:column}
[hidden]{display:none!important}
header{display:flex;align-items:center;gap:4px;padding:0 16px;background:var(--pan);border-bottom:1px solid var(--bord)}
header b{margin-right:16px;padding:13px 0}
header a{color:var(--doux);text-decoration:none;padding:13px 12px;border-bottom:2px solid transparent}
header a.actif{color:var(--txt);border-color:var(--acc)}
input,select,button{font:inherit;color:var(--txt);background:#0e1115;border:1px solid var(--bord);border-radius:6px;padding:6px 8px}
button{cursor:pointer}button.p{background:var(--acc);border-color:var(--acc);color:#fff}
.vide{color:var(--doux);padding:30px}.err{color:var(--rouge);font-size:12px;min-height:1em}
/* applications */
#v-apps{flex:1;overflow:auto;padding:20px 24px}
.tete{display:flex;gap:8px;align-items:center;margin-bottom:16px}.tete h2{margin:0 auto 0 0;font-size:18px}
#grille{display:grid;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:14px}
.carte{position:relative;background:var(--pan);border:1px solid var(--bord);border-radius:12px;padding:18px 12px 14px;text-align:center;transition:.15s}
.carte:hover{border-color:var(--acc);transform:translateY(-2px)}
.carte a.ouvrir{position:absolute;inset:0;border-radius:12px}
.carte .ico{font-size:38px;display:block;line-height:1.2}.carte .nom{display:block;font-weight:600;margin-top:6px}
.carte .adr{display:block;color:var(--doux);font-size:12px;margin-top:2px}
.pt{position:absolute;top:10px;left:10px;width:9px;height:9px;border-radius:50%;background:#555}
.pt.running{background:var(--vert)}.pt.exited,.pt.dead{background:var(--rouge)}.pt.restarting,.pt.paused,.pt.created{background:var(--jaune)}
.act{position:absolute;top:4px;right:4px;display:flex;gap:2px;opacity:0;z-index:2}.carte:hover .act{opacity:1}
.act button{background:#0e1115cc;border:0;padding:3px 6px;font-size:12px}
#detect{margin-top:28px}#detect h3{font-size:15px}
.ligne{display:flex;align-items:center;gap:10px;padding:8px 10px;border-bottom:1px solid var(--bord)}
.ligne .pt{position:static;flex:none}.ligne .n{font-weight:600;min-width:140px}.ligne .im{color:var(--doux);font-size:12px;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
dialog{background:var(--pan);color:var(--txt);border:1px solid var(--bord);border-radius:12px;width:min(380px,92vw)}
dialog::backdrop{background:#0009}dialog form{display:flex;flex-direction:column;gap:10px}
dialog label{display:flex;flex-direction:column;gap:4px;color:var(--doux);font-size:12px}
dialog h3{margin:0}.btns{display:flex;justify-content:flex-end;gap:8px}
/* logs */
#v-logs{flex:1;display:flex;min-height:0}
aside{width:250px;background:var(--pan);border-right:1px solid var(--bord);display:flex;flex-direction:column}
#liste{flex:1;overflow:auto;padding:6px}
.src{display:flex;align-items:center;gap:8px;padding:8px 10px;border-radius:6px;cursor:pointer}
.src:hover{background:#222932}.src.actif{background:#24364d}
.src .ic{font-size:11px;width:14px}.src .n{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.src .x{opacity:0;border:0;background:none;color:var(--doux);padding:0 2px}.src:hover .x{opacity:1}.src .x:hover{color:var(--rouge)}
#ajout{padding:12px;border-top:1px solid var(--bord);display:flex;flex-direction:column;gap:6px}
main{flex:1;display:flex;flex-direction:column;min-width:0}
#barre{display:flex;gap:8px;align-items:center;padding:10px 14px;border-bottom:1px solid var(--bord);flex-wrap:wrap}
#titre{font-weight:600;margin-right:auto}#info{color:var(--doux);font-size:12px}
#filtre{width:200px}#barre label{display:flex;gap:4px;align-items:center;color:var(--doux)}
pre{flex:1;margin:0;overflow:auto;padding:10px 14px;font:12.5px/1.45 ui-monospace,Menlo,monospace;white-space:pre-wrap;word-break:break-all}
.l-err{color:var(--rouge)}.l-warn{color:var(--jaune)}.l-ok{color:var(--vert)}mark{background:#6b5a00;color:#fff}
@media(max-width:700px){#v-logs{flex-direction:column}aside{width:auto;max-height:40vh}}
</style></head><body>
<header><b>🗄️ {{NOM}}</b><a href="#apps" id="t-apps">Applications</a><a href="#logs" id="t-logs">Logs</a></header>

<section id="v-apps">
  <div class="tete"><h2>Applications</h2>
    <button id="b-detect">🔍 Détecter les conteneurs</button><button class="p" id="b-ajout">+ Ajouter</button></div>
  <div id="grille"></div>
  <div id="detect" hidden></div>
</section>

<section id="v-logs" hidden>
  <aside>
    <div id="liste"></div>
    <form id="ajout">
      <b>+ Ajouter un log</b>
      <input id="a-nom" placeholder="Nom affiché" required>
      <select id="a-type"><option value="fichier">Fichier</option><option value="docker">Conteneur Docker</option></select>
      <input id="a-src" list="sugg" placeholder="ex. trier.log ou gluetun" required>
      <datalist id="sugg"></datalist>
      <button class="p">Ajouter</button>
      <span id="a-err" class="err"></span>
    </form>
  </aside>
  <main>
    <div id="barre">
      <span id="titre">—</span><span id="info"></span>
      <input id="filtre" placeholder="Filtrer…">
      <select id="lignes"><option>200</option><option selected>500</option><option>2000</option><option>10000</option></select>
      <label><input type="checkbox" id="auto" checked> auto 5 s</label>
      <button id="maj">↻</button>
    </div>
    <pre id="log"></pre>
  </main>
</section>

<dialog id="dlg"><form id="f-app">
  <h3 id="dlg-t">Ajouter une application</h3>
  <label>Nom<input name="nom" required></label>
  <label>Icône (un emoji)<input name="icone" maxlength="8" placeholder="🔗"></label>
  <label>Adresse : un port (8411), port + chemin (5000/photo) ou une URL<input name="url" required placeholder="8411, 5000/photo ou https://…"></label>
  <label>Conteneur, pour l'état et les logs (facultatif)<input name="conteneur" list="l-cont"></label>
  <datalist id="l-cont"></datalist>
  <div class="err" id="dlg-err"></div>
  <div class="btns"><button type="button" id="dlg-non">Annuler</button><button class="p">Enregistrer</button></div>
</form></dialog>

<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[c]);
async function api(u,o){const r=await fetch(u,o),d=await r.json();if(!r.ok)throw new Error(d.erreur||r.status);return d}
const json=(m,d)=>({method:m,headers:{'Content-Type':'application/json'},body:JSON.stringify(d)});

/* ---------- navigation ---------- */
function vue(){const v=location.hash==='#logs'?'logs':'apps';
  $('v-apps').hidden=v!=='apps';$('v-logs').hidden=v!=='logs';
  $('t-apps').className=v==='apps'?'actif':'';$('t-logs').className=v==='logs'?'actif':'';
  if(v==='logs')afficher(true);else majEtats()}
window.onhashchange=vue;

/* ---------- applications ---------- */
let apps=[],etats={},conts=[],edition=-1;
const lien=u=>/^\d+(\/|$)/.test(u)?`http://${location.hostname}:${u}`:u;
const court=u=>/^\d+(\/|$)/.test(u)?':'+u:u.replace(/^https?:\/\//,'').replace(/\/$/,'');
const ICONES=[[/photo|foto/,'📷'],[/drive/,'☁️'],[/file ?station|fichier/,'📁'],[/download ?station/,'📥'],[/audio|music|musique/,'🎵'],
  [/video|vidéo/,'🎞️'],[/calend/,'📅'],[/contact/,'👥'],[/chat/,'💬'],[/note/,'📝'],[/surveillance|camera|caméra/,'📹'],[/qbit|torrent/,'🧲'],[/adguard|pihole/,'🛡️'],[/jitsi|meet/,'🎥'],[/pyload|download|autodl/,'⬇️'],[/plex|jellyfin|emby/,'🎬'],
  [/heic|photo|immich/,'🖼️'],[/gluetun|vpn|wireguard/,'🔒'],[/dsm|synology/,'🗄️'],[/portainer|docker/,'🐳'],[/dash|log/,'📜']];
const icone=n=>(ICONES.find(([r])=>r.test(n.toLowerCase()))||[,'🔗'])[1];
async function chargerApps(){apps=await api('api/apps');grille()}
function grille(){
  $('grille').innerHTML=apps.length?'':'<div class="vide">Aucune application. Clique sur « + Ajouter » ou « Détecter ».</div>';
  apps.forEach((a,i)=>{
    const e=etats[a.conteneur],d=document.createElement('div');d.className='carte';
    d.innerHTML=`<a class="ouvrir" href="${esc(lien(a.url))}" target="_blank" rel="noopener" title="Ouvrir ${esc(a.nom)}"></a>
      ${a.conteneur?`<span class="pt ${e?esc(e.etat):''}" title="${esc(a.conteneur)} : ${esc(e?e.statut:'conteneur introuvable')}"></span>`:''}
      <span class="ico">${esc(a.icone)}</span><span class="nom">${esc(a.nom)}</span><span class="adr">${esc(court(a.url))}</span>
      <span class="act">${a.conteneur?'<button data-a="logs" title="Logs">📜</button>':''}<button data-a="edit" title="Modifier">✏️</button>
      ${i?'<button data-a="gauche" title="Déplacer à gauche">◀</button>':''}<button data-a="suppr" title="Retirer">✕</button></span>`;
    d.querySelectorAll('.act button').forEach(b=>b.onclick=ev=>{ev.preventDefault();actionApp(b.dataset.a,i)});
    $('grille').appendChild(d)});
}
async function actionApp(a,i){const x=apps[i];
  if(a==='edit')return ouvrirDlg(x,i);
  if(a==='logs')return voirLogsConteneur(x.nom,x.conteneur);
  if(a==='gauche')apps=await api(`api/apps/${i}/gauche`,{method:'POST'});
  if(a==='suppr'){if(!confirm(`Retirer la tuile « ${x.nom} » ? (l'application n'est pas touchée)`))return;apps=await api('api/apps/'+i,{method:'DELETE'})}
  grille();if(!$('detect').hidden)detecter()}
function ouvrirDlg(a,i){edition=i??-1;const f=$('f-app');f.reset();$('dlg-err').textContent='';
  $('dlg-t').textContent=edition<0?'Ajouter une application':'Modifier '+a.nom;
  for(const k of ['nom','icone','url','conteneur'])f[k].value=(a&&a[k])||'';
  $('l-cont').innerHTML=conts.map(c=>`<option value="${esc(c.nom)}">`).join('');
  $('dlg').showModal();f.nom.focus()}
$('dlg-non').onclick=()=>$('dlg').close();
$('f-app').onsubmit=async e=>{e.preventDefault();const f=e.target,d={};
  for(const k of ['nom','icone','url','conteneur'])d[k]=f[k].value.trim();
  if(!d.icone)d.icone=icone(d.nom+' '+d.conteneur);
  try{apps=await api(edition<0?'api/apps':'api/apps/'+edition,json(edition<0?'POST':'PUT',d))}catch(err){$('dlg-err').textContent=err.message;return}
  $('dlg').close();grille();if(!$('detect').hidden)detecter()};
$('b-ajout').onclick=()=>ouvrirDlg(null);
async function majEtats(){conts=await api('api/conteneurs').catch(()=>[]);etats={};for(const c of conts)etats[c.nom]=c;grille()}
async function detecter(){await majEtats();const d=$('detect');d.hidden=false;
  if(!conts.length){d.innerHTML='<h3>Conteneurs</h3><div class="vide">Docker n\'est pas joignable (socket non monté ?).</div>';return}
  const pris=new Set(apps.map(a=>a.url));
  d.innerHTML='<h3>Conteneurs du NAS</h3>'+conts.map(c=>`<div class="ligne"><span class="pt ${esc(c.etat)}" title="${esc(c.statut)}"></span>
    <span class="n">${esc(c.nom)}</span><span class="im">${esc(c.image)} · ${esc(c.statut)}</span>
    ${c.ports.length?c.ports.map(p=>pris.has(String(p))?`<span class="im" style="flex:none">:${p} ✓</span>`
      :`<button data-c="${esc(c.nom)}" data-p="${p}">+ :${p}</button>`).join(''):'<span class="im" style="flex:none">pas de port publié</span>'}
    <button data-l="${esc(c.nom)}" title="Logs">📜</button></div>`).join('');
  d.querySelectorAll('button[data-c]').forEach(b=>b.onclick=()=>ouvrirDlg({nom:b.dataset.c,icone:icone(b.dataset.c),url:b.dataset.p,conteneur:b.dataset.c}));
  d.querySelectorAll('button[data-l]').forEach(b=>b.onclick=()=>voirLogsConteneur(b.dataset.l,b.dataset.l))}
$('b-detect').onclick=()=>$('detect').hidden?detecter():($('detect').hidden=true);

/* ---------- logs ---------- */
let sources=[],courant=+(localStorage.logCourant||0),temp=null,texte='',sugg={fichiers:[],conteneurs:[]};
const ERR=/\b(error|erreur|err|fatal|panic|failed|echec|impossible)\b|échec|❌/i,
      WARN=/\b(warn|warning|attention)\b|⚠/i,
      OK=/✅|terminé|rangé|\b(healthy|meilleur|choisi|ok)\b/i;
async function chargerSources(){sources=await api('api/sources');if(courant>=sources.length)courant=0;liste()}
function voirLogsConteneur(nom,cont){const i=sources.findIndex(s=>s.type==='docker'&&s.source===cont);
  if(i>=0){courant=i;temp=null;localStorage.logCourant=i}else temp={nom,type:'docker',source:cont};
  liste();if(location.hash==='#logs')afficher(true);else location.hash='#logs'}
function liste(){
  const L=$('liste');L.innerHTML='';
  if(temp){const d=document.createElement('div');d.className='src actif';
    d.innerHTML=`<span class="ic">🐳</span><span class="n">${esc(temp.nom)} <i style="color:var(--doux)">(temporaire)</i></span><button class="x" style="opacity:1" title="Garder dans la liste">📌</button>`;
    d.querySelector('.x').onclick=async()=>{sources=await api('api/sources',json('POST',temp));courant=sources.length-1;localStorage.logCourant=courant;temp=null;liste()};
    L.appendChild(d)}
  if(!sources.length&&!temp)L.innerHTML='<div class="vide">Aucun log</div>';
  sources.forEach((s,i)=>{
    const d=document.createElement('div');d.className='src'+(!temp&&i===courant?' actif':'');
    d.innerHTML=`<span class="ic">${s.type==='docker'?'🐳':'📄'}</span><span class="n" title="${esc(s.source)}">${esc(s.nom)}</span><button class="x" title="Retirer">✕</button>`;
    d.onclick=()=>{courant=i;temp=null;localStorage.logCourant=i;liste();afficher(true)};
    d.querySelector('.x').onclick=async e=>{e.stopPropagation();if(!confirm(`Retirer « ${s.nom} » de la liste ? (le fichier n'est pas supprimé)`))return;
      sources=await api('api/sources/'+i,{method:'DELETE'});if(courant>=sources.length)courant=Math.max(0,sources.length-1);liste();afficher(true)};
    L.appendChild(d)});
}
async function afficher(enBas){
  const s=temp||sources[courant];if(!s){$('titre').textContent='—';$('log').innerHTML='';return}
  $('titre').textContent=s.nom;
  const pre=$('log'),colle=enBas||pre.scrollHeight-pre.scrollTop-pre.clientHeight<40;
  const url=temp?`api/log?conteneur=${encodeURIComponent(temp.source)}`:`api/log?i=${courant}`;
  const d=await api(`${url}&lignes=${$('lignes').value}`).catch(e=>({erreur:e.message}));
  if(d.erreur){texte='';pre.innerHTML=`<div class="vide">⚠️ ${esc(d.erreur)}</div>`;$('info').textContent='';return}
  texte=d.texte;
  $('info').textContent=d.modifie?`modifié ${new Date(d.modifie*1000).toLocaleString('fr-FR')} · ${(d.taille/1024).toFixed(0)} Ko`:`conteneur ${s.source}`;
  rendu();if(colle)pre.scrollTop=pre.scrollHeight;
}
function rendu(){
  const f=$('filtre').value.trim().toLowerCase(),re=f?new RegExp(f.replace(/[.*+?^${}()|[\]\\]/g,'\\$&'),'gi'):null,out=[];
  for(const l of texte.split('\n')){
    if(f&&!l.toLowerCase().includes(f))continue;
    const c=ERR.test(l)?'l-err':WARN.test(l)?'l-warn':OK.test(l)?'l-ok':'';
    let h=esc(l);if(re)h=h.replace(re,m=>`<mark>${m}</mark>`);
    out.push(c?`<span class="${c}">${h}</span>`:h)}
  $('log').innerHTML=out.length?out.join('\n'):'<div class="vide">(vide)</div>';
}
function majSugg(){const l=$('a-type').value==='docker'?sugg.conteneurs:sugg.fichiers;$('sugg').innerHTML=l.map(x=>`<option value="${esc(x)}">`).join('')}
$('a-type').onchange=majSugg;
$('ajout').onsubmit=async e=>{e.preventDefault();$('a-err').textContent='';
  try{sources=await api('api/sources',json('POST',{nom:$('a-nom').value,type:$('a-type').value,source:$('a-src').value}))}
  catch(err){$('a-err').textContent=err.message;return}
  courant=sources.length-1;temp=null;localStorage.logCourant=courant;$('ajout').reset();majSugg();liste();afficher(true)};
$('filtre').oninput=rendu;$('lignes').onchange=()=>afficher(true);$('maj').onclick=()=>afficher(false);

setInterval(()=>{if(document.hidden)return;if(location.hash==='#logs'){if($('auto').checked)afficher(false)}else majEtats()},5000);
api('api/suggestions').then(d=>{sugg=d;majSugg()}).catch(()=>{});
Promise.all([chargerApps(),chargerSources()]).then(vue);
</script></body></html>"""


if __name__ == "__main__":
    print(f"Tableau de bord sur http://0.0.0.0:{PORT}  (logs : {RACINE}, apps : {APPS})", flush=True)
    http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Gestion).serve_forever()
