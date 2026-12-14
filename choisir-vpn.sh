#!/bin/bash
# choisir-vpn.sh
# Teste chaque serveur AirVPN décrit dans endpoints/*.conf (WireGuard),
# mesure l'envoi et la réception à travers gluetun, puis garde le plus rapide.
#
# Usage :
#   bash choisir-vpn.sh            -> teste tout et applique le meilleur
#   bash choisir-vpn.sh --simuler  -> teste tout, affiche le classement, remet la config d'origine
#   bash choisir-vpn.sh --forcer   -> teste même si le serveur actuel est assez rapide
#   ajouter --tous                 -> ignore l'API AirVPN et teste tous les .conf
#
# Les fichiers .conf viennent du Config Generator d'AirVPN (Linux, WireGuard, un serveur par fichier).
# Le MTU du compose n'est pas modifié (on garde celui qui est réglé).

set -u
# Le Planificateur de tâches DSM a un PATH réduit (sans /usr/local/bin, où est docker)
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:$PATH

DIR=${DIR:-/volume1/docker/seedbox}   # dossier contenant compose.yaml et endpoints/
VPN_CT=${VPN_CT:-gluetun}             # conteneur VPN (service compose du même nom)
APP_CT=${APP_CT:-qbittorrent}         # conteneur qui passe par le VPN (sert aux mesures, doit avoir curl)
COMPOSE="$DIR/compose.yaml"
ENDPOINTS="$DIR/endpoints"
LOG="$DIR/choisir-vpn.log"
LOCK=/tmp/choisir-vpn.lock
FLUX=4            # connexions simultanées par mesure
UP_MO=10          # Mo envoyés par connexion (en dessous de 10, la mesure devient imprécise)
RECEPTION_S=10    # durée max de la mesure de réception, en secondes
ATTENTE_MAX=90    # délai MAX pour que le tunnel soit prêt (on continue dès qu'il l'est, souvent ~15 s)
# Si le serveur actuel envoie au moins ce débit (Mo/s), on le garde sans rien tester
# ni redémarrer (0 = toujours tout tester). Ignoré avec --simuler ou --forcer.
SEUIL_OK=${SEUIL_OK:-20}
# Durée max de tout le passage, en minutes (0 = illimité). Au-delà, plus aucun
# nouveau serveur n'est testé et le meilleur trouvé jusque-là est retenu.
# Se change au lancement : DUREE_MAX_MIN=0 bash choisir-vpn.sh --simuler
DUREE_MAX_MIN=${DUREE_MAX_MIN:-20}
# Présélection par l'API AirVPN (https://airvpn.org/api/status/) : au lieu de tester
# tous les .conf, on ne teste que les CANDIDATS serveurs du/des PAYS qui ont le plus
# de bande passante libre, parmi ceux d'au moins BW_MIN Mbit/s de capacité.
# Si l'API ne répond pas, tous les .conf sont testés comme avant.
PAYS=${PAYS-nl}              # codes pays AirVPN, séparés par des virgules (vide = tous)
CANDIDATS=${CANDIDATS:-6}     # nombre de serveurs à tester (0 = tous les .conf, sans API)
BW_MIN=${BW_MIN:-10000}       # capacité mini en Mbit/s (10000 = garde les serveurs 20 Gbit/s)
VILLES=${VILLES-}            # villes gardées, séparées par des virgules, ex. Amsterdam (vide = toutes)

SIMULER=0; FORCER=0
for a in "$@"; do
  case "$a" in
    --simuler) SIMULER=1 ;;
    --forcer)  FORCER=1 ;;
    --tous)    CANDIDATS=0 ;;   # ignore l'API, teste tous les .conf
  esac
done

exec > >(tee -a "$LOG") 2>&1
log() { echo "$(date '+%F %T') $*"; }

# Un seul lancement à la fois
if ! mkdir "$LOCK" 2>/dev/null; then
  log "Déjà en cours (verrou $LOCK), abandon."
  exit 0
fi
trap 'rmdir "$LOCK" 2>/dev/null' EXIT

cd "$DIR" || { log "Dossier $DIR introuvable"; exit 1; }

# Au démarrage du NAS, attendre que Docker réponde (5 min max)
for i in $(seq 1 60); do docker info >/dev/null 2>&1 && break; sleep 5; done
if ! err=$(docker info 2>&1 >/dev/null); then
  log "Docker ne répond pas, abandon (utilisateur $(id -un), docker : $(command -v docker || echo introuvable))."
  log "  $(echo "$err" | tail -n 1)"
  exit 1
fi

shopt -s nullglob
CONFS=("$ENDPOINTS"/*.conf)
if [ ${#CONFS[@]} -eq 0 ]; then
  log "Aucun fichier .conf dans $ENDPOINTS, rien à faire."
  exit 0
fi

cp "$COMPOSE" "$COMPOSE.avant-choix"

# Coupe une commande trop longue (si la commande timeout existe sur le NAS)
T() { local s="$1"; shift; if command -v timeout >/dev/null 2>&1; then timeout "$s" "$@"; else "$@"; fi; }

get() { sed -n "s/^$1 *= *//p" "$2" | tr -d '\r' | head -1; }

resoudre() {
  local h="$1"
  if [[ "$h" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then echo "$h"; return; fi
  ping -c 1 -W 2 "$h" 2>/dev/null | head -1 | sed -E 's/^[^(]*\(([0-9.]+)\).*/\1/'
}

remplacer() {  # remplacer VARIABLE valeur
  [ -n "$2" ] || return 0
  grep -q "$1=" "$COMPOSE" || { log "  ! $1 absent du compose"; return 1; }
  sed -i "s#^\( *- $1=\).*#\1$2#" "$COMPOSE"
}

appliquer_conf() {  # appliquer_conf fichier.conf ip port
  local f="$1"
  remplacer WIREGUARD_PRIVATE_KEY   "$(get PrivateKey "$f")"
  remplacer WIREGUARD_PRESHARED_KEY "$(get PresharedKey "$f")"
  remplacer WIREGUARD_PUBLIC_KEY    "$(get PublicKey "$f")"
  remplacer WIREGUARD_ADDRESSES     "$(get Address "$f" | cut -d, -f1 | tr -d ' ')"
  remplacer WIREGUARD_ENDPOINT_IP   "$2"
  remplacer WIREGUARD_ENDPOINT_PORT "$3"
}

redemarrer() {
  T 180 docker compose up -d --force-recreate "$VPN_CT" "$APP_CT" >/dev/null 2>&1
  local t=0
  # On vérifie toutes les 2 s : on repart dès que le tunnel est prêt,
  # ATTENTE_MAX n'est qu'un plafond en cas de serveur qui ne répond pas.
  while [ $t -lt $ATTENTE_MAX ]; do
    docker logs "$VPN_CT" 2>&1 | grep -q 'healthy!' && { sleep 3; return 0; }
    sleep 2; t=$((t + 2))
  done
  return 1
}

mesurer_envoi() {
  T 90 docker exec "$APP_CT" sh -c "for i in \$(seq 1 $FLUX); do (head -c $((UP_MO * 1000000)) /dev/urandom | curl -s -m 60 -o /dev/null -w '%{speed_upload}\n' --data-binary @- https://speed.cloudflare.com/__up) & done; wait" \
    | awk '{s+=$1} END {printf "%.1f", s/1048576}'
}

mesurer_reception() {
  T $((RECEPTION_S + 20)) docker exec "$APP_CT" sh -c "for i in \$(seq 1 $FLUX); do curl -s -m $RECEPTION_S -o /dev/null -w '%{speed_download}\n' https://proof.ovh.net/files/100Mb.dat & done; wait" \
    | awk '{s+=$1} END {printf "%.1f", s/1048576}'
}

# Ctrl+C ou arrêt : remettre la configuration d'origine
interrompu() {
  log "Interrompu : retour à la configuration d'origine."
  cp "$COMPOSE.avant-choix" "$COMPOSE"
  redemarrer || log "ATTENTION : le tunnel d'origine ne répond pas."
  exit 130
}
trap interrompu INT TERM

# Raccourci : si le serveur actuel est déjà rapide, on ne touche à rien
if [ $SIMULER -eq 0 ] && [ $FORCER -eq 0 ] && [ "$SEUIL_OK" != "0" ]; then
  actuel=$(mesurer_envoi)
  if awk -v u="$actuel" -v s="$SEUIL_OK" 'BEGIN {exit !(u >= s)}'; then
    log "Serveur actuel OK : envoi $actuel Mo/s (seuil $SEUIL_OK Mo/s), aucun changement."
    exit 0
  fi
  log "Serveur actuel trop lent : envoi $actuel Mo/s (seuil $SEUIL_OK Mo/s), recherche d'un meilleur."
fi

# Serveurs AirVPN classés par bande passante libre : "libre_Mbit nom", le meilleur en premier
classement_airvpn() {
  T 20 curl -s -m 15 https://airvpn.org/api/status/ \
    | tr -d '\r\n' \
    | grep -o '{[^{}]*"public_name"[^{}]*}' \
    | awk -v pays=",$PAYS," -v villes=",$VILLES," -v bwmin="$BW_MIN" '
        function champ(k) {
          if (!match($0, "\"" k "\" *: *\"?[^\",}]*")) return ""
          v = substr($0, RSTART, RLENGTH); sub(/^"[^"]*" *: *"?/, "", v); gsub(/ +$/, "", v); return v
        }
        {
          if (pays != ",," && index(pays, "," champ("country_code") ",") == 0) next
          if (villes != ",," && index(tolower(villes), "," tolower(champ("location")) ",") == 0) next
          if (champ("health") != "ok" || champ("bw_max") + 0 < bwmin) next
          print champ("bw_max") - champ("bw"), champ("public_name")
        }' \
    | sort -nr
}

nom_court() { local n; n=$(basename "$1" .conf | cut -d_ -f3); echo "${n:-$(basename "$1" .conf)}"; }

if [ "$CANDIDATS" -gt 0 ]; then
  CLASSEMENT=$(classement_airvpn)
  if [ -z "$CLASSEMENT" ]; then
    log "API AirVPN injoignable ou aucun serveur ne correspond (PAYS=$PAYS, VILLES=$VILLES, BW_MIN=$BW_MIN) : test de tous les .conf."
  else
    CHOISIS=()
    while read -r libre serveur; do
      for f in "${CONFS[@]}"; do
        if [ "$(nom_court "$f")" = "$serveur" ]; then
          CHOISIS+=("$f"); log "Candidat : $serveur ($((libre / 1000)) Gbit/s libres)"; break
        fi
      done
      [ ${#CHOISIS[@]} -ge "$CANDIDATS" ] && break
    done <<< "$CLASSEMENT"
    if [ ${#CHOISIS[@]} -gt 0 ]; then
      CONFS=("${CHOISIS[@]}")
    else
      log "Aucun serveur conseillé par l'API n'a de .conf dans $ENDPOINTS : test de tous les .conf."
    fi
  fi
fi

RESULTATS=$(mktemp)
log "=== Test de ${#CONFS[@]} serveur(s) ==="

DEBUT=$SECONDS
for f in "${CONFS[@]}"; do
  if [ "$DUREE_MAX_MIN" -gt 0 ] && [ $((SECONDS - DEBUT)) -ge $((DUREE_MAX_MIN * 60)) ]; then
    log "Durée max de ${DUREE_MAX_MIN} min atteinte : arrêt des tests, on garde le meilleur trouvé."
    break
  fi
  nom=$(nom_court "$f")   # AirVPN_NL-Amsterdam_Felix_UDP-1637-Entry3 -> Felix
  ep=$(get Endpoint "$f")
  hote=${ep%:*}; port=${ep##*:}
  ip=$(resoudre "$hote")
  if ! [[ "$ip" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    log "$nom : impossible de trouver l'IP de '$hote', ignoré"
    continue
  fi
  appliquer_conf "$f" "$ip" "$port"
  if ! redemarrer; then
    log "$nom ($ip:$port) : tunnel non établi en ${ATTENTE_MAX}s, ignoré"
    continue
  fi
  up=$(mesurer_envoi); down=$(mesurer_reception)
  # Score : l'envoi compte le plus (partage), la réception départage
  score=$(awk -v u="$up" -v d="$down" 'BEGIN {printf "%.1f", u + d/4}')
  log "$nom ($ip:$port) : envoi $up Mo/s | réception $down Mo/s | score $score"
  echo "$score|$nom|$f|$ip|$port|$up|$down" >> "$RESULTATS"
done

if [ ! -s "$RESULTATS" ]; then
  log "Aucun serveur n'a fonctionné : retour à la configuration d'origine."
  cp "$COMPOSE.avant-choix" "$COMPOSE"
  redemarrer || log "ATTENTION : le tunnel d'origine ne répond pas non plus."
  rm -f "$RESULTATS"; exit 1
fi

log "--- Classement ---"
sort -t'|' -k1 -nr "$RESULTATS" | awk -F'|' '{printf "  %-20s envoi %6s Mo/s  réception %6s Mo/s  score %s\n", $2, $6, $7, $1}'

IFS='|' read -r score nom f ip port up down < <(sort -t'|' -k1 -nr "$RESULTATS" | head -1)
rm -f "$RESULTATS"

if [ $SIMULER -eq 1 ]; then
  log "Simulation : meilleur = $nom. Retour à la configuration d'origine."
  cp "$COMPOSE.avant-choix" "$COMPOSE"
  redemarrer || log "ATTENTION : le tunnel d'origine ne répond pas."
  exit 0
fi

appliquer_conf "$f" "$ip" "$port"
if redemarrer; then
  log "=== Serveur retenu : $nom ($ip:$port), envoi $up Mo/s, réception $down Mo/s ==="
else
  log "Le meilleur serveur ($nom) ne répond plus : retour à la configuration d'origine."
  cp "$COMPOSE.avant-choix" "$COMPOSE"
  redemarrer || log "ATTENTION : le tunnel d'origine ne répond pas non plus."
  exit 1
fi
