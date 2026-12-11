# Phone Farm

Piloter plusieurs téléphones Android (Redmi, Samsung, Honor…) branchés sur un PC Linux, depuis
n'importe quel autre ordinateur, comme s'ils étaient branchés en câble. Pensé pour tester des jeux.

Ce que vous obtenez :

- **Un panneau web** : tous les téléphones en miniatures vidéo (≈30 images/s) ; celui sur lequel vous
  cliquez s'affiche en grand et se contrôle à la souris, au clavier et au tactile. Installation d'APK sur un ou tous les téléphones, lancement/arrêt
  du jeu, logs (logcat) en direct, captures d'écran, enregistrement vidéo, ADB Wi-Fi, commande `adb shell`.
  Mode **« Reproduire mes gestes »** (optionnel) : ce que vous faites sur le téléphone actif est rejoué
  sur les téléphones cochés.
- **ADB « comme en câblé » depuis un autre PC** : `adb`, `scrcpy`, Android Studio ou Unity voient les
  téléphones du Linux comme des téléphones locaux (via un tunnel SSH).
- **Un serveur MCP** : Claude (Claude Code sur un autre PC, ou Claude Duet via un connecteur
  personnalisé) peut regarder l'écran, toucher, glisser, taper, lancer le jeu, lire les logs, etc.,
  directement sur les vrais téléphones.

La partie vidéo et contrôle utilise le petit serveur de [scrcpy](https://github.com/Genymobile/scrcpy)
(Genymobile, licence Apache 2.0), version **5.0.1**, téléchargé et vérifié (SHA-256) à l'installation.
Rien n'est installé sur les téléphones : le serveur scrcpy est copié dans `/data/local/tmp` pendant la
session et supprimé ensuite.

---

## 1. Matériel conseillé

- Un PC Linux **Debian 12+, Ubuntu 22.04+ ou Arch Linux** (Manjaro, EndeavourOS et autres dérivées d'Arch
  marchent aussi). Un mini-PC ou un vieux portable suffit.
- **Un hub USB alimenté** (avec sa propre prise secteur) si vous branchez 3–4 téléphones : les ports du PC
  seuls ne fournissent souvent pas assez de courant, et les téléphones se déconnectent.
- **Des câbles « données »**, pas des câbles de charge seule. Si un téléphone n'apparaît pas, changez de câble
  en premier.
- Idéalement des téléphones dédiés aux tests (sans vos comptes personnels).

## 2. Installation sur le Linux

Le même script `install.sh` reconnaît tout seul la distribution (fichier `/etc/os-release`).

### Debian / Ubuntu

```bash
sudo apt install -y git
git clone https://github.com/tidic84/PhoneHub.git
cd PhoneHub
sudo ./install.sh
```

### Arch Linux (et dérivées)

```bash
sudo pacman -Syu --needed git
git clone https://github.com/tidic84/PhoneHub.git
cd PhoneHub
sudo ./install.sh
```

Sur Arch, mettez le système à jour avant (`pacman -Syu`, comme ci-dessus) : le script installe les paquets
avec `pacman -S --needed` sans faire de mise à jour partielle. Il installe `android-tools` (adb),
`android-udev` (règles USB Android, s'il est disponible), `python`, `openssl`, `curl`, `rsync`, `iproute2` et
`ffmpeg`.
Le groupe d'accès USB s'appelle **`adbusers`** sur Arch (il n'y a pas de `plugdev`). Pas besoin du paquet
`scrcpy` : le script télécharge lui-même la bonne version du serveur et du client scrcpy.

### Ce que fait le script

1. installe `adb`, les règles USB Android, Python et `ffmpeg` ;
2. ajoute votre utilisateur au groupe d'accès USB (`plugdev` sur Debian/Ubuntu, `adbusers` sur Arch) et
   ajoute une règle udev générique qui donne accès à tout téléphone en mode débogage USB, quelle que soit
   la marque ;
3. copie le programme dans `/opt/phone-farm` avec son environnement Python ;
4. télécharge `scrcpy-server` v5.0.1 et le client scrcpy v5.0.1 (version statique officielle, pour
   l'enregistrement vidéo, sur PC x86_64) et vérifie leurs empreintes SHA-256 ;
5. crée `/etc/phone-farm/config.toml`, un certificat HTTPS auto-signé, vous demande un **mot de passe**
   pour le panneau et génère un **jeton** pour le serveur MCP ;
6. installe et démarre deux services : `phone-farm` (panneau web) et `phone-farm-mcp` (MCP HTTP, en local).

**Ensuite, déconnectez-vous de votre session Linux puis reconnectez-vous** (ou redémarrez) pour que le
groupe `plugdev` (ou `adbusers` sur Arch) soit pris en compte, et rebranchez les téléphones.

Vérifier que tout va bien :

```bash
/opt/phone-farm/.venv/bin/python -m phonefarm -c /etc/phone-farm/config.toml doctor
```

Commandes utiles :

```bash
sudo systemctl status phone-farm          # état du panneau
journalctl -u phone-farm -f               # journaux en direct
sudo systemctl restart phone-farm phone-farm-mcp
sudo /opt/phone-farm/.venv/bin/python -m phonefarm -c /etc/phone-farm/config.toml set-password
```

## 3. Préparer chaque téléphone

Sur tous les téléphones :

1. Activez les **Options pour les développeurs** : touchez 7 fois le **numéro de build** (voir chaque marque).
2. Dans les Options pour les développeurs, activez **Débogage USB**.
3. Conseillé : activez **Rester activé** (l'écran ne s'éteint pas en charge) et désactivez le verrouillage
   de l'écran sur les téléphones de test.
4. Branchez le téléphone, déverrouillez-le et acceptez **« Autoriser le débogage USB »** en cochant
   **« Toujours autoriser sur cet ordinateur »**.

### Xiaomi / Redmi / POCO (HyperOS ou MIUI)

- Paramètres › À propos du téléphone › touchez 7× **Version d'HyperOS** (ou **Version de MIUI**).
- Paramètres › Paramètres supplémentaires › Options pour les développeurs :
  - **Débogage USB** : activé ;
  - **Débogage USB (paramètres de sécurité)** : **obligatoire**, sinon la vidéo s'affiche mais **les clics et
    le clavier ne marchent pas** ;
  - **Installer via USB** : activé, sinon `adb install` est refusé.
- Ces deux dernières options demandent souvent d'être connecté à un compte Xiaomi, parfois avec une carte SIM
  insérée. Si l'option refuse de s'activer, essayez avec les données mobiles activées.
- Si une fenêtre de confirmation apparaît à chaque installation d'APK, il faut l'accepter sur le téléphone
  (une fois par installation).

### Samsung (One UI)

- Paramètres › À propos du téléphone › Informations sur le logiciel › touchez 7× **Numéro de version**.
- Paramètres › Options de développement › **Débogage USB**.
- One UI 6 et plus : désactivez le **Blocage automatique** (Paramètres › Sécurité et confidentialité ›
  Blocage automatique). Quand il est activé, il bloque les commandes envoyées par câble USB.
- L'autorisation de débogage peut être redemandée après une mise à jour : il suffit de la réaccepter.

### Honor (MagicOS)

- Paramètres › À propos du téléphone › touchez 7× **Numéro de build**.
- Paramètres › Système et mises à jour › Options pour les développeurs › **Débogage USB**, et si elle existe
  l'option **« Autoriser le débogage ADB en mode charge uniquement »**.
- Au branchement, choisissez le mode USB **Transfert de fichiers** si le téléphone le demande. Ignorez la
  proposition d'installer HiSuite.
- Certains modèles demandent de confirmer sur l'écran chaque installation d'APK par ADB.

### Après le branchement

Le panneau affiche l'état de chaque téléphone :

| État affiché | Que faire |
| --- | --- |
| vidéo visible | tout est bon |
| En attente d'autorisation | déverrouiller le téléphone et accepter « Autoriser le débogage USB » |
| Accès USB refusé par Linux | se reconnecter à la session Linux (groupe `plugdev` ou `adbusers`), rebrancher |
| Hors ligne | débrancher/rebrancher, changer de câble ou de port |

## 4. Le panneau web

Ouvrez **`https://<ip-du-linux>:8443`** depuis n'importe quel PC du réseau local (Chrome, Edge ou Firefox
récent). Le navigateur prévient que le certificat est auto-signé : c'est normal, acceptez (« Paramètres
avancés › Continuer »). Le HTTPS est nécessaire : le navigateur refuse de décoder la vidéo sur une page en
`http://`, sauf sur `http://localhost`.

La page montre **tous les téléphones en miniatures vivantes** (à gauche sur un ordinateur, en bandeau
défilant en haut sur un téléphone) et **un téléphone actif en grand** au centre. Cliquez sur une miniature
pour en faire le téléphone actif : c'est le seul qui reçoit la souris, le doigt et le clavier, les autres
ne bougent pas. `Alt + ↑ / ↓` passe au téléphone précédent ou suivant ; au-delà de 6 téléphones, un champ
**Filtrer** retrouve un modèle ou un numéro de série. La page s'adapte à l'ordinateur, à la tablette et au
téléphone, en thème clair ou sombre (bouton soleil/lune).

Sur le téléphone actif :

| Action | Comment |
| --- | --- |
| Toucher / glisser | clic gauche / glisser avec la souris (ou le doigt sur une tablette, multi-touch compris) |
| Retour, accueil, applis récentes | la barre ◁ ○ □ sous l'écran ; clic droit = retour, clic molette = accueil |
| Défilement | molette |
| Clavier | cliquez d'abord sur l'écran (cadre bleu) puis tapez ; Ctrl+V colle votre presse-papiers |
| Marche/arrêt, volume, rotation | boutons en haut à droite de l'écran |
| Texte long | bouton clavier : ouvre une zone de saisie |
| Capture / vidéo | appareil photo : capture PNG ; rond : enregistre la vidéo (WebM) jusqu'au second clic |
| Logs | bouton document : logcat en direct, filtrable par appli, niveau et texte, téléchargeable |
| Plein écran | dernier bouton de la barre |
| ADB Wi-Fi | « Passer en Wi-Fi » dans la carte **Ce téléphone** ; vous pouvez ensuite le débrancher |

Carte **Appli à tester** : nom du paquet (par exemple `com.studio.monjeu`, proposé automatiquement), puis
**Lancer**, **Arrêter** ou **Données** (efface les données de l'appli), sur **Ce téléphone**, les téléphones
**Cochés** ou **Tous**. **Installer un APK** (en haut) propose les mêmes choix ; on peut y glisser le fichier.

Carte **Plusieurs téléphones** : cochez des téléphones dans la liste (case en haut à gauche de chaque
miniature), puis activez **Reproduire mes gestes** si vous voulez que ce que vous faites sur le téléphone
actif soit rejoué sur les téléphones cochés. C'est désactivé par défaut. Les positions sont proportionnelles
à l'écran : sur des téléphones de formats différents, le geste tombe au même endroit relatif, ce qui marche
bien pour les menus de jeu centrés mais peut décaler les éléments collés aux bords.

La page ne charge rien depuis Internet (ni police, ni bibliothèque) : tout est dans `phonefarm/static/`,
sans étape de compilation.

Le clavier envoie les lettres, chiffres et espace comme de vraies touches Android (pratique pour les jeux qui
lisent le clavier), en respectant la disposition AZERTY ; les autres caractères (accents, ponctuation) sont
envoyés comme du texte.

## 5. ADB « comme en câblé » depuis un autre PC

L'idée : votre PC parle au serveur `adb` du Linux à travers un tunnel SSH chiffré. Tous les outils (adb,
scrcpy, Android Studio, Unity, Godot…) voient alors les téléphones du Linux comme s'ils étaient branchés sur
votre PC. Il faut un accès SSH au Linux (`sudo apt install openssh-server` sur Debian/Ubuntu,
`sudo pacman -S openssh && sudo systemctl enable --now sshd` sur Arch).

Sur votre PC (Linux, macOS ou Windows avec OpenSSH), arrêtez d'abord votre `adb` local, puis ouvrez le
tunnel et laissez ce terminal ouvert :

```bash
adb kill-server
ssh -N -L 5037:localhost:5037 -L 27183:localhost:27183 utilisateur@ip-du-linux
```

Dans un autre terminal :

```bash
adb devices                          # liste les téléphones du Linux
adb -s <serial> install monjeu.apk
adb -s <serial> logcat
scrcpy -s <serial> --force-adb-forward   # fenêtre scrcpy native, très réactive
```

Android Studio et Unity utilisent aussi le port 5037 : avec le tunnel ouvert (et sans `adb` local démarré),
**Build and Run** installe et lance directement le jeu sur les téléphones du Linux.

Remarques :

- Les versions d'`adb` du PC et du Linux doivent être assez proches. En cas d'erreur
  « adb server version doesn't match », utilisez une version d'adb similaire des deux côtés.
- scrcpy doit être en version 5.x sur votre PC pour `--force-adb-forward` comme ci-dessus (voir la doc
  « Tunnels » de scrcpy).
- N'exposez jamais le port 5037 sur le réseau (`adb -a`) : il n'est ni chiffré ni protégé.

## 6. Accès depuis l'extérieur de la maison

**N'ouvrez aucun port sur votre box internet.** Utilisez un VPN maillé comme
[Tailscale](https://tailscale.com) (gratuit pour un usage perso) :

```bash
# Sur le Linux et sur chaque PC :
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
```

Sur Arch, Tailscale est dans les dépôts : `sudo pacman -S tailscale && sudo systemctl enable --now tailscaled`,
puis `sudo tailscale up`.

Ensuite, depuis n'importe où, utilisez l'adresse Tailscale du Linux (`tailscale ip -4`, du type
`100.x.y.z`) : `https://100.x.y.z:8443` pour le panneau et `ssh utilisateur@100.x.y.z` pour le tunnel ADB.
Pour le serveur MCP, le script `scripts/setup-tailscale.sh` fait toute la configuration (voir 7 c).

## 7. Claude pilote les téléphones (serveur MCP)

Le serveur MCP donne à Claude ces outils :

| Outil | Rôle |
| --- | --- |
| `list_devices` | liste les téléphones (marque, modèle, Android, écran, état) |
| `screenshot`, `screenshot_all` | capture d'écran d'un téléphone, ou de tous pour comparer |
| `tap`, `double_tap`, `long_press`, `swipe` | gestes, en pixels de la dernière capture |
| `type_text`, `press_key` | texte (ASCII) et touches (retour, accueil, entrée, volume…) |
| `list_apps`, `launch_app`, `stop_app`, `clear_app_data` | gestion des applis |
| `install_apk` | installe un APK du dossier `/opt/phone-farm/apks` ou depuis une URL https |
| `get_logcat`, `clear_logcat` | logs, filtrables (ex. `grep="FATAL|ANR"` pour les plantages) |
| `dump_ui`, `tap_element` | arbre des éléments Android et clic par texte (peu utile dans un moteur de jeu) |
| `device_state` | appli au premier plan, écran allumé, orientation, batterie, température |
| `wait` | attendre un chargement |
| `start_recording`, `stop_recording` | filmer l'écran d'un téléphone pendant que Claude joue (voir plus bas) |
| `list_recordings`, `get_recording_link`, `delete_recording` | vidéos filmées : liste, lien de téléchargement, suppression |
| `adb_shell` | commande libre — **désactivée par défaut** (`[mcp] allow_shell = true` pour l'activer) |

Le paramètre `device` accepte le numéro de série ou un bout du nom : `"redmi"`, `"samsung"`, `"honor"`.

Pour installer un APK depuis Claude, déposez-le dans `/opt/phone-farm/apks/` sur le Linux, puis demandez par
exemple « installe monjeu.apk sur tous les téléphones ».

#### Filmer l'écran

`start_recording(device, name)` lance l'enregistrement et rend la main tout de suite : Claude fait ses gestes,
puis `stop_recording(device)` arrête proprement, range la vidéo dans `/opt/phone-farm/recordings/` et donne
sa durée, sa taille et un **lien de téléchargement**. Un enregistrement à la fois par téléphone, mais plusieurs
téléphones peuvent filmer en même temps. `max_seconds` (300 par défaut) arrête la prise tout seul.

Deux façons de filmer, choisies automatiquement :

| | client scrcpy (par défaut) | screenrecord (intégré à Android) |
| --- | --- | --- |
| Durée | sans limite | 180 s par fichier : les prises plus longues sont recollées avec ffmpeg (petit saut possible au raccord) |
| Son du téléphone | oui, Android 11 et plus (`audio=true`) | non |
| Sur le téléphone | seulement le petit serveur scrcpy, comme pour le panneau | fichier temporaire dans `/data/local/tmp`, effacé à l'arrêt (jamais dans la galerie) |

Pour le son : sur Android 11 le téléphone doit être **déverrouillé** au lancement, et son haut-parleur se tait
pendant l'enregistrement. Le son est coupé par défaut. Si le client scrcpy ne démarre pas (sans son demandé),
la prise bascule toute seule sur screenrecord.

**Le lien de téléchargement** (`https://<machine>.<reseau>.ts.net/recordings/<nom>.mp4?exp=…&sig=…`) n'existe
qu'avec le serveur MCP HTTP et `[mcp] public_url` renseigné. Il est signé avec une clé dérivée du jeton MCP,
ne donne accès qu'à ce fichier et expire au bout d'une heure (`[recording] link_minutes`, ou
`get_recording_link(name, valid_minutes)` jusqu'à 24 h). Le jeton MCP n'y figure pas, mais quiconque a le lien
peut télécharger la vidéo jusqu'à son expiration : ne le publiez pas. Changer le jeton (`gen-token`) invalide
tous les liens déjà donnés. Sans lien (stdio, Claude Code via SSH), les fichiers se récupèrent avec `scp`.

### a) Claude Code sur le Linux lui-même

```bash
claude mcp add phone-farm -- /opt/phone-farm/.venv/bin/python -m phonefarm -c /etc/phone-farm/config.toml mcp
```

### b) Claude Code sur un autre PC (recommandé : via SSH)

Avec une connexion SSH par clé (sans mot de passe à taper) vers le Linux :

```bash
claude mcp add phone-farm -- ssh utilisateur@ip-du-linux /opt/phone-farm/.venv/bin/python -m phonefarm -c /etc/phone-farm/config.toml mcp
```

Pas de port à ouvrir, tout passe par SSH (et marche aussi via Tailscale).

### c) Claude Code sur un autre PC, via un tunnel Tailscale (HTTPS privé)

Sans SSH : le Linux publie le serveur MCP en HTTPS **uniquement sur votre réseau Tailscale**
(`tailscale serve`), avec un vrai certificat. Personne en dehors de vos appareils ne peut le joindre, et le
jeton reste obligatoire en plus.

Sur le Linux (Debian, Ubuntu ou Arch) :

```bash
cd PhoneHub
sudo ./scripts/setup-tailscale.sh
```

(ou directement à l'installation : `sudo ./install.sh --tailscale`)

Le script installe Tailscale si besoin, démarre `tailscaled`, lance `tailscale up` (**ouvrez le lien
affiché** pour autoriser la machine dans votre compte Tailscale ; c'est la seule étape manuelle), remet le
serveur MCP en écoute locale (`127.0.0.1`) et le publie sur `https://<machine>.<reseau>.ts.net/mcp`. Il
affiche l'adresse exacte à la fin. Cette configuration est gardée par Tailscale : elle revient toute seule
après un redémarrage.

Si Tailscale répond que HTTPS n'est pas activé, ouvrez la console Tailscale › DNS, activez **MagicDNS** et
les **certificats HTTPS**, puis relancez le script.

Sur l'autre PC (connecté au même réseau Tailscale) :

```bash
sudo grep '^token' /etc/phone-farm/config.toml    # sur le Linux, pour lire le jeton
claude mcp add --transport http phone-farm https://<machine>.<reseau>.ts.net/mcp --header "Authorization: Bearer <JETON>"
```

Autres commandes : `sudo ./scripts/setup-tailscale.sh status` (état), `sudo ./scripts/setup-tailscale.sh off`
(arrêter la publication).

Facultatif, pour limiter qui peut joindre la machine : `docs/tailscale-acl.hujson` contient une politique
d'accès à coller dans la console Tailscale › Access controls (étiquette `tag:phonefarm`, ports MCP, panneau
et SSH ouverts aux membres du réseau, Funnel réservé à cette machine). Pour poser l'étiquette à la première
connexion : `sudo ./scripts/setup-tailscale.sh --tag`.

### d) Claude Duet ou claude.ai (connecteur personnalisé)

Un connecteur personnalisé est appelé **depuis les serveurs d'Anthropic**, pas depuis votre PC : il lui faut
une **adresse HTTPS publique**, et il ne peut pas envoyer d'en-tête `Authorization` fixe (sauf pour
certaines organisations, en bêta). Phone Farm propose donc une **connexion OAuth** : en ajoutant le
connecteur, Claude vous envoie sur une page Phone Farm qui demande **le mot de passe du panneau web**.
Une fois autorisé, Claude garde la connexion (jeton renouvelé automatiquement) ; vous n'avez rien à recopier.

**1. Sur le Linux** (mise à jour puis publication publique) :

```bash
cd PhoneHub
git pull
sudo ./install.sh                         # met à jour le programme et les services, garde votre config
sudo ./scripts/setup-tailscale.sh public  # Tailscale Funnel : adresse HTTPS publique
```

Le script active Funnel, renseigne `public_url` dans `/etc/phone-farm/config.toml` (ce qui active OAuth)
et affiche l'adresse du connecteur, par exemple `https://machine.reseau.ts.net/mcp`. Si Tailscale répond
que Funnel n'est pas autorisé, suivez le lien qu'il affiche (ou ajoutez l'attribut `funnel` dans la
politique d'accès, voir `docs/tailscale-acl.hujson`), puis relancez le script.

**2. Dans Claude Duet** : Réglages › Plugins (ou Connexions, selon l'app) › **Ajouter un connecteur
personnalisé**. Sur claude.ai : Personnaliser › Connecteurs › **Add custom connector**.

| Champ | Valeur |
| --- | --- |
| Nom | `Phone Farm` |
| URL du serveur MCP | `https://<machine>.<reseau>.ts.net/mcp` (exactement l'adresse affichée par le script) |
| Authentification (si demandée) | « Sign in now » / se connecter maintenant |
| Client OAuth (si demandé) | **« Register automatically »** (enregistrement automatique) |
| ID et secret client OAuth | **laisser vides** |

**3. Cliquez sur Ajouter, puis Connecter.** Une page « Autoriser l'accès aux téléphones ? » s'ouvre :
vérifiez que le retour indique `claude.ai`, tapez le mot de passe du panneau Phone Farm et cliquez sur
**Autoriser**. Le connecteur apparaît alors connecté, avec ses outils (`list_devices`, `screenshot`…).

Claude Code peut utiliser la même adresse, soit avec le jeton en en-tête :

```bash
claude mcp add --transport http phone-farm https://<machine>.<reseau>.ts.net/mcp --header "Authorization: Bearer <JETON>"
```

soit sans en-tête (`claude mcp add --transport http phone-farm https://<machine>.<reseau>.ts.net/mcp`) :
Claude Code ouvre alors la même page de connexion dans votre navigateur.

**Solution de secours : l'URL secrète.** Si la connexion OAuth échoue, ajoutez le connecteur avec
l'adresse `https://<machine>.<reseau>.ts.net/t/<JETON>/mcp` et choisissez « No sign-in » / sans
connexion. C'est plus simple mais moins sûr : le jeton fait partie de l'adresse, qui peut se retrouver dans
des journaux ou des captures d'écran, et quiconque la connaît pilote les téléphones. Préférez OAuth.

Pour un tunnel **Cloudflare** au lieu de Funnel (`cloudflared tunnel --url http://127.0.0.1:8765`),
mettez vous-même l'adresse obtenue dans `[mcp] public_url` puis `sudo systemctl restart phone-farm-mcp`
(un tunnel « trycloudflare » change d'adresse à chaque lancement : il faut alors refaire le connecteur).

**Sécurité, à lire :**

- Avec Funnel, la page de connexion est joignable depuis Internet : choisissez un **mot de passe solide**
  pour le panneau (`sudo /opt/phone-farm/.venv/bin/python -m phonefarm -c /etc/phone-farm/config.toml set-password`,
  puis `sudo systemctl restart phone-farm phone-farm-mcp`). Les essais sont limités à 10 par 10 minutes.
- Pour **déconnecter tous les connecteurs** d'un coup, changez le jeton MCP :
  `sudo /opt/phone-farm/.venv/bin/python -m phonefarm -c /etc/phone-farm/config.toml gen-token` puis
  `sudo systemctl restart phone-farm-mcp`. Il faudra reconnecter Claude Duet (et mettre à jour Claude Code).
- Les jetons OAuth sont gardés hachés dans `/var/lib/phone-farm/oauth.json` (accès 1 jour, renouvellement
  90 jours).
- Gardez `adb_shell` désactivé tant que vous n'en avez pas besoin.
- Utilisez des téléphones de test sans vos comptes personnels : Claude voit tout ce qui s'affiche.
- Coupez l'accès public quand vous ne vous en servez pas : `sudo ./scripts/setup-tailscale.sh private`
  (retour au réseau Tailscale seulement) ou `sudo ./scripts/setup-tailscale.sh off`.
- Seul le serveur MCP est publié ; le panneau web reste accessible uniquement en local ou via Tailscale.

### Exemples de demandes à Claude

- « Lance com.studio.monjeu sur le Redmi, joue le tutoriel et dis-moi si quelque chose bloque. »
- « Fais une capture des trois téléphones sur l'écran titre et compare l'affichage. »
- « Installe la nouvelle version, lance-la sur le Samsung et regarde dans les logs s'il y a un plantage. »

Les jeux Unity/Unreal/Godot dessinent tout dans une seule surface : Claude s'appuie alors sur les captures
d'écran plutôt que sur `dump_ui`.

## 8. Configuration

Tout est dans `/etc/phone-farm/config.toml` (modèle commenté : `config.example.toml`). Les réglages les plus
utiles :

- `[video] max_size` (1024 par défaut) : baissez à 720 si le réseau est lent ou si un téléphone affiche
  un écran noir ; `0` = résolution native.
- `[video] bit_rate`, `max_fps` : qualité et fluidité de la vidéo.
- `[video] video_encoder` : forcer un encodeur si un modèle pose problème
  (liste : `scrcpy -s <serial> --list-encoders` sur un PC avec scrcpy).
- `[server] allow_shell` : zone `adb shell` du panneau.
- `[mcp] allow_shell` : outil `adb_shell` pour Claude.
- `[recording]` : dossier des vidéos, façon de filmer (`auto`, `scrcpy`, `screenrecord`), durée maximale,
  place libre minimale et validité des liens.

Après une modification : `sudo systemctl restart phone-farm phone-farm-mcp`.

## 9. Dépannage

- **« no permissions » / Accès USB refusé** : vérifiez `groups` (doit contenir `plugdev`, ou `adbusers` sur Arch), reconnectez-vous,
  rebranchez. Si un `adb` a été lancé un jour avec `sudo`, faites `sudo adb kill-server` puis
  `sudo systemctl restart phone-farm`.
- **La vidéo s'affiche mais les clics ne font rien (Xiaomi)** : « Débogage USB (paramètres de sécurité) ».
- **Écran noir** dans le panneau : baissez `max_size` à 720, ou essayez un autre `video_encoder`. Certaines
  applis (banque, vidéo protégée) sont volontairement noires en capture.
- **« Ce navigateur ne peut pas décoder la vidéo »** : ouvrez le panneau en `https://`.
- **Les téléphones se déconnectent** : hub USB alimenté, autres câbles, désactiver la mise en veille USB du
  Linux.
- **Le jeu détecte le mode développeur** : certains jeux avec anti-triche refusent de tourner quand le
  débogage USB est actif ; ce n'est pas contournable côté Phone Farm.
- **Logs détaillés** : `journalctl -u phone-farm -f`, ou lancer à la main avec `-v` :
  `/opt/phone-farm/.venv/bin/python -m phonefarm -v -c /etc/phone-farm/config.toml serve`.

## 10. Pour les développeurs

```
phonefarm/
  adb.py          appels adb (liste, infos, captures, installs…)
  scrcpy.py       client du serveur scrcpy v5.0.1 (vidéo H.264 + contrôle)
  control.py      encodage binaire des gestes/touches (vérifié contre les tests de scrcpy)
  devices.py      détection des téléphones, diffusion vidéo vers plusieurs navigateurs
  web.py          serveur web (Starlette/uvicorn), API, WebSockets, connexion
  mcp_server.py   serveur MCP (stdio et Streamable HTTP avec jeton)
  recording.py    enregistrement vidéo de l'écran (client scrcpy ou screenrecord) et liens signés
  oauth.py        connexion OAuth (connecteur Claude Duet / claude.ai), page de consentement
  static/         page web sans build ni CDN (HTML/CSS/JS, décodage vidéo WebCodecs dans le navigateur)
scripts/          setup-tailscale.sh : publication du serveur MCP via Tailscale (serve / funnel)
docs/             exemple de politique d'accès Tailscale
tests/            tests avec un faux adb et un faux téléphone qui envoie une vraie vidéo H.264
```

Lancer les tests (ffmpeg requis) :

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest pytest-asyncio httpx
.venv/bin/python -m pytest -q
```

Le protocole scrcpy change entre versions : `scrcpy_version` dans la config doit correspondre exactement au
fichier `scrcpy-server` installé. Pour changer de version, mettez à jour l'URL et l'empreinte SHA-256 dans
`install.sh` (elles figurent dans `install_release.sh` du dépôt scrcpy) et vérifiez le format du flux dans
`doc/develop.md`.
