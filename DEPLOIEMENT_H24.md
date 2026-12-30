# 🚀 Mise en ligne H24 Gratuite (Render + Supabase + UptimeRobot)

Ce dossier `trading_alert_bot` est prêt à tourner **H24 gratuitement** en ligne (accessible sur téléphone & PC).

---

## Étape 1 — Mettre le dossier sur un nouveau dépôt GitHub
Dans un terminal ouvert dans `c:\Users\AKASHI\Videos\anti\trading_alert_bot` :
```powershell
git init
git add .
git commit -m "Initial commit - Trading Alert Bot H24"
git branch -M main
git remote add origin https://github.com/TON_PSEUDO/trading-alert-bot.git
git push -u origin main
```

---

## Étape 2 — Déployer gratuitement sur Render
1. Va sur **https://dashboard.render.com** → **New +** → **Blueprint** (ou **Web Service**).
2. Sélectionne ton nouveau dépôt GitHub `trading-alert-bot`.
3. Render détecte automatiquement `render.yaml` (`Free`, région `Frankfurt`, `/health`).
4. Renseigne ces variables d'environnement sur Render :
   - `ADMIN_PIN` : choisis un code PIN (ex. `2580`) — seul toi pourras créer/modifier/supprimer des alertes sur ton lien public.
   - `DISCORD_WEBHOOK_URL` : ton lien Webhook Discord.
   - `SUPABASE_URL` : la **même** URL Supabase que ton `smc_bot`.
   - `SUPABASE_KEY` : la **même** clé Supabase (`anon` ou `service_role`) que ton `smc_bot`. *(Aucune nouvelle table à créer : le bot utilise automatiquement ta table `signals` existante sans toucher aux signaux de `smc_bot` !)*
   - *(Si tu utilises un tout nouveau projet Supabase vide, exécute juste ce SQL une fois : `create table signals (id bigint generated always as identity primary key, created_at timestamptz default now(), key text, data jsonb); create index on signals(key);`)*
   - `MT5_BRIDGE_TOKEN` : un mot de passe secret (ex. `mt5_monsecret_99`) si tu veux envoyer les prix MT5 Weltrade vers Render.

Une fois déployé, Render te donne ton lien : `https://trading-alert-bot-xxxx.onrender.com`.

---

## Étape 3 — Garder le bot éveillé H24 (empêcher la veille des 15 min)
Sur Render Free, un serveur s'endort après **15 minutes** sans requête HTTP. Pour le garder allumé **24h/24 et 7j/7** :
1. Crée un compte gratuit sur **https://cron-job.org** ou **https://uptimerobot.com**.
2. Ajoute un moniteur HTTP(S) sur :
   `https://trading-alert-bot-xxxx.onrender.com/health`
3. Règle l'intervalle sur **toutes les 5 ou 10 minutes**.

*(En bonus, le workflow GitHub `.github/workflows/keep_alive.yml` est aussi inclus : ajoute `RENDER_BOT_URL` dans `Settings > Secrets and variables > Actions > Variables` sur GitHub).*

---

## Optionnel — Relier ton MT5 (Weltrade) au bot en ligne
Si tu veux aussi surveiller `GainX`, `PainX`, `FX Vol` sur ton lien Render :
1. Dans MT5 : **Outils > Options > Experts** → coche *Autoriser WebRequest* et ajoute `https://trading-alert-bot-xxxx.onrender.com`.
2. Sur le graphique MT5, dans les paramètres de `Trading_Alert_MT5_Bridge.mq5` :
   - `InpBotUrl` = `https://trading-alert-bot-xxxx.onrender.com`
   - `InpBridgeToken` = la valeur de `MT5_BRIDGE_TOKEN` choisie sur Render.
