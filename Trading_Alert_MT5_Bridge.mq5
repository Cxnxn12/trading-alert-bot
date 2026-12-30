//+------------------------------------------------------------------+
//|                                     Trading_Alert_MT5_Bridge.mq5 |
//|     Pont Temps Réel MT5 -> Trading Alert Bot (Local ou Render)   |
//|                       AUCUN ORDRE EXÉCUTÉ                        |
//+------------------------------------------------------------------+
#property copyright "Trading Alert Bot"
#property version   "1.10"
#property strict

input string InpBotUrl          = "http://127.0.0.1:8055"; // URL du Bot (ex: https://ton-alert-bot.onrender.com)
input string InpBridgeToken     = "";                      // MT5_BRIDGE_TOKEN (si déployé en ligne sur Render)
input int    InpRefreshSeconds  = 2;                       // Fréquence d'envoi des prix (secondes)
input bool   InpSendMarketWatch = true;                    // Envoyer tous les actifs de l'Observation du Marché

//+------------------------------------------------------------------+
//| Initialisation                                                   |
//+------------------------------------------------------------------+
int OnInit()
{
   EventSetTimer(MathMax(1, InpRefreshSeconds));
   Comment("⏳ Trading Alert MT5 Bridge démarrage...");
   return(INIT_SUCCEEDED);
}

//+------------------------------------------------------------------+
//| Désinitialisation                                                |
//+------------------------------------------------------------------+
void OnDeinit(const int reason)
{
   EventKillTimer();
   Comment("");
}

//+------------------------------------------------------------------+
//| Active automatiquement les symboles demandés par le bot Web      |
//+------------------------------------------------------------------+
void ActivateWantedSymbols(const string responseJson)
{
   int pos = StringFind(responseJson, "\"wanted_symbols\"");
   if(pos < 0) return;
   int openBr = StringFind(responseJson, "[", pos);
   int closeBr = StringFind(responseJson, "]", openBr);
   if(openBr < 0 || closeBr <= openBr) return;

   string inside = StringSubstr(responseJson, openBr + 1, closeBr - openBr - 1);
   if(StringLen(inside) == 0) return;

   string parts[];
   int cnt = StringSplit(inside, ',', parts);
   for(int i = 0; i < cnt; i++)
   {
      string sym = parts[i];
      StringReplace(sym, "\"", "");
      StringTrimLeft(sym);
      StringTrimRight(sym);
      if(StringLen(sym) > 0)
         SymbolSelect(sym, true);
   }
}

//+------------------------------------------------------------------+
//| Envoi des ticks toutes les X secondes                            |
//+------------------------------------------------------------------+
void OnTimer()
{
   int total = SymbolsTotal(InpSendMarketWatch);
   string json = "{\"ticks\":[";
   int sent = 0;

   // Toujours inclure le symbole du graphique actuel
   MqlTick curTick;
   if(SymbolInfoTick(_Symbol, curTick))
   {
      int d = (int)SymbolInfoInteger(_Symbol, SYMBOL_DIGITS);
      if(d <= 0 || d > 8) d = 5;
      json += "{\"symbol\":\"" + _Symbol + "\","
            + "\"bid\":" + DoubleToString(curTick.bid, d) + ","
            + "\"ask\":" + DoubleToString(curTick.ask, d) + "}";
      sent++;
   }

   for(int i = 0; i < total; i++)
   {
      string sym = SymbolName(i, InpSendMarketWatch);
      if(sym == _Symbol || StringLen(sym) == 0) continue;

      MqlTick t;
      if(!SymbolInfoTick(sym, t)) continue;
      if(t.bid <= 0 && t.ask <= 0) continue;

      int d = (int)SymbolInfoInteger(sym, SYMBOL_DIGITS);
      if(d <= 0 || d > 8) d = 5;

      if(sent > 0) json += ",";
      json += "{\"symbol\":\"" + sym + "\","
            + "\"bid\":" + DoubleToString(t.bid, d) + ","
            + "\"ask\":" + DoubleToString(t.ask, d) + "}";
      sent++;
   }
   json += "]}";

   char postData[];
   int len = StringToCharArray(json, postData, 0, WHOLE_ARRAY, CP_UTF8);
   if(len > 0) ArrayResize(postData, len - 1);

   char result[];
   string resHeaders;
   string baseUrl = InpBotUrl;
   if(StringLen(baseUrl) > 0 && StringSubstr(baseUrl, StringLen(baseUrl) - 1, 1) == "/")
      baseUrl = StringSubstr(baseUrl, 0, StringLen(baseUrl) - 1);

   string url = baseUrl + "/api/mt5/ticks";
   string headers = "Content-Type: application/json\r\n";
   if(StringLen(InpBridgeToken) > 0)
      headers += "X-Bridge-Token: " + InpBridgeToken + "\r\n";

   ResetLastError();
   int code = WebRequest("POST", url, headers, 5000, postData, result, resHeaders);
   if(code == -1)
   {
      int err = GetLastError();
      if(err == 4014)
      {
         Comment("⚠️ ACTION REQUISE DANS MT5 :\n"
                 "Menu Outils > Options > Experts\n"
                 "Coche 'Autoriser WebRequest pour les URL listées' et ajoute :\n"
                 + baseUrl);
      }
      else
      {
         Comment("⚠️ Bot d'alerte hors ligne sur " + baseUrl + " (Erreur " + IntegerToString(err) + ")");
      }
      return;
   }

   if(code == 401)
   {
      Comment("❌ Token MT5 refusé (401). Vérifie InpBridgeToken = MT5_BRIDGE_TOKEN.");
      return;
   }

   if(code == 200)
   {
      string resp = CharArrayToString(result, 0, WHOLE_ARRAY, CP_UTF8);
      ActivateWantedSymbols(resp);
      Comment("🟢 Trading Alert Bot — Pont MT5 ACTIF (Aucun ordre passé)\n"
              "Serveur : " + baseUrl + "\n"
              "Actifs transmis en direct : " + IntegerToString(sent) + "\n"
              "Dernière mise à jour : " + TimeToString(TimeLocal(), TIME_SECONDS));
   }
}
//+------------------------------------------------------------------+
