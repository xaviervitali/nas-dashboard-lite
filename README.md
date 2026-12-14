# nas-dashboard-lite

Un tableau de bord léger pour NAS (Synology ou autre) : **ouvrir ses applications en un clic** et **lire ses logs** depuis le navigateur.

Un seul fichier Python, **aucune dépendance**, lancé dans un conteneur `python:3.12-alpine`.

![Capture du tableau de bord](docs/apercu.png)

## Fonctionnalités

**Applications**
- Une tuile par application : un port (`8080`), un port + chemin (`5000/photo` pour Synology Photos) ou une URL complète.
- Pastille d'état du conteneur associé (🟢 en marche, 🔴 arrêté), mise à jour toute seule.
- Bouton **« Détecter les conteneurs »** : liste les conteneurs Docker et leurs ports publiés, une tuile en un clic.
- Ajout, modification, réordonnancement et suppression depuis la page. Icône devinée d'après le nom.

**Logs**
- Fichiers de log (sous un dossier monté) et sortie des conteneurs Docker.
- Couleurs pour les erreurs / avertissements / succès, filtre, rafraîchissement automatique toutes les 5 s.
- La liste des logs s'édite depuis la page.

## Installation

```bash
docker run -d --name dashboard --restart unless-stopped -p 8899:8899 \
  -e NOM_NAS="Mon NAS" \
  -e CONFIG=/app/logs-web.json \
  -v /volume1/docker/dashboard:/app \
  -v /volume1/docker/mes-logs:/data \
  -v /var/run/docker.sock:/var/run/docker.sock:ro \
  python:3.12-alpine python3 /app/dashboard.py
```

Placez `dashboard.py` dans `/volume1/docker/dashboard`, puis ouvrez `http://<ip-du-nas>:8899`.
Un exemple `docker-compose` est fourni : [`compose.example.yaml`](compose.example.yaml).

| Variable | Rôle | Défaut |
|---|---|---|
| `RACINE` | Dossier où sont lus les fichiers de log (rien n'est lisible en dehors) | `/data` |
| `CONFIG` | Fichier JSON de la liste des logs | `$RACINE/logs-web.json` |
| `APPS` | Fichier JSON des tuiles | à côté de `CONFIG` (`apps.json`) |
| `PORT` | Port d'écoute | `8899` |
| `NOM_NAS` | Nom affiché dans l'en-tête | `NAS` |
| `DOCKER_SOCK` | Socket Docker (état, détection, logs des conteneurs) | `/var/run/docker.sock` |

## ⚠️ Sécurité

- **Pas d'authentification** : à utiliser sur le réseau local uniquement. N'ouvrez pas le port sur votre box ; pour un accès distant, passez par un VPN (WireGuard, Tailscale…).
- Le socket Docker donne beaucoup de pouvoir sur l'hôte. Le serveur ne fait que des requêtes de **lecture** (liste des conteneurs, logs), mais le montage `:ro` ne restreint pas l'API Docker. Retirez ce montage si vous n'avez besoin que des logs fichiers.
- Les chemins de fichiers sont confinés à `RACINE` (`../` refusé).

## Bonus : `choisir-vpn.sh`

Script pour une stack [gluetun](https://github.com/qdm12/gluetun) en WireGuard (fournisseur `custom`) : il teste chaque serveur décrit par un fichier `.conf` dans `endpoints/`, mesure le débit montant et descendant **à travers le tunnel**, puis bascule `compose.yaml` sur le plus rapide.

```bash
bash choisir-vpn.sh            # garde le serveur actuel s'il est assez rapide, sinon teste et applique le meilleur
bash choisir-vpn.sh --forcer   # teste tout et applique le meilleur
bash choisir-vpn.sh --simuler  # teste tout, affiche le classement, remet la config d'origine
```

- Variables : `DIR` (dossier du `compose.yaml`), `VPN_CT` (conteneur VPN, défaut `gluetun`), `APP_CT` (conteneur qui passe par le VPN et sert aux mesures, doit avoir `curl`), `SEUIL_OK` (Mo/s), `DUREE_MAX_MIN`.
- Sauvegarde `compose.yaml.avant-choix`, remet la config d'origine en cas d'échec ou de Ctrl+C, verrou contre les lancements simultanés.
- Écrit dans `choisir-vpn.log`, lisible depuis le tableau de bord.
- Pensé pour être lancé au démarrage et toutes les 6 h (Planificateur de tâches DSM ou cron).

Les fichiers `.conf` contiennent vos clés privées : ne les versionnez jamais (voir `.gitignore`).

## Licence

MIT
