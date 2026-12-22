//+------------------------------------------------------------------+
//|                                              EA_BrandNew_VIP.mq5 |
//|   Standalone VIP XAUUSD 1-2-3-4-5 Pyramid Execution & Manager EA |
//|   Reads queued signals from FILE_COMMON/BrandNew-LearningX/      |
//|   signals/*.json and manages partial TP1, BE+, TP2 lock, trail,  |
//|   auto-invalidation, Friday flatten, and triple-tier daily halt. |
//+------------------------------------------------------------------+
#property copyright "BrandNew-LearningX"
#property version   "1.00"

#include <Trade\Trade.mqh>
#include <Trade\PositionInfo.mqh>
#include <Trade\OrderInfo.mqh>
#include "..\Include\JsonLite.mqh"

//--- Inputs
input group "=== General & Bridge ==="
input long   InpMagicNumber            = 20262222;            // Magic Number (isolated from EA-LearningX)
input string InpBridgeFolder           = "BrandNew-LearningX";// Subfolder inside Common\Files
input int    InpPollIntervalMs         = 500;                 // Fast inbox & command poll interval (ms)
input int    InpStateWriteIntervalMs   = 1000;                // Periodic ea_state.json / HUD interval (ms)

input group "=== Risk & Safety Guards ==="
input double InpMaxSpreadUSD           = 0.60;  // Max allowed spread in USD
input double InpMaxDailyLossPct        = 40.0;  // Daily max REALIZED loss halt (% day start)
input double InpEmergencyFloatLossPct  = 55.0;  // Emergency FLOATING DD halt (% day start; 0=off)
input double InpPeakGivebackHaltPct    = 35.0;  // Intraday peak-balance trailing halt (%; 0=off)
input double InpMaxRiskPerSignalPct    = 50.0;  // Safety cap per signal payload (% equity)
input double InpMaxZoneChaseUSD        = 1.50;  // Max distance past zone_start for instant market layer
input int    InpFridayFlattenHourUTC   = 20;    // Friday flatten UTC hour (<0=off)
input int    InpFridayFlattenMinUTC    = 30;    // Friday flatten UTC minute

input group "=== SOP TP1 / BE / Runner Trail ==="
input double InpPostTP1_BE_USD         = 0.30;  // BE lock buffer (+USD) after TP1 hits
input double InpRunnerTrailUSD         = 2.00;  // Runner trail distance (USD) after TP1
input double InpRunnerTrailStepUSD     = 0.25;  // Min SL ratchet step (USD)
input bool   InpCloseUnsplittableAtTP1 = false; // If 0.01 cannot split (single layer): true=close all, false=move BE+
input bool   InpBankOneLayerAtTP1      = true;  // Multi-layer 0.01 SOP: close 1 layer at TP1, BE+ rest

//--- Active VIP signal metadata (persisted to active_signals.csv)
struct ActiveVipSignal
  {
   string prefix;
   string direction;
   string invalidate_on;
   long   expires_at;
   double sl_price;
   double tp1_price;
   double tp2_price;
   double tp3_price;
   double zone_start;
   int    zone_hit;
  };

//--- Globals
CTrade          g_trade;
CPositionInfo   g_pos;
COrderInfo      g_ord;

string          g_signals_dir;
string          g_command_path;
string          g_state_path;
string          g_active_csv_path;

bool            g_paused_by_user   = false;
bool            g_daily_halt       = false;
int             g_last_day_of_year = -1;
double          g_daily_start_eq   = 0.0;
double          g_daily_peak_bal   = 0.0;
long            g_blackout_until   = 0;
double          g_last_cmd_hash    = 0.0;
long            g_last_cmd_ts      = 0;
string          g_last_status      = "Ready";
ulong           g_last_state_ms    = 0;

ActiveVipSignal g_signals[];
double          g_seen_sig_hashes[];

//+------------------------------------------------------------------+
//| Helpers                                                          |
//+------------------------------------------------------------------+
double NormPrice(const double price)
  {
   double tick_size = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_SIZE);
   int digits = (int)SymbolInfoInteger(_Symbol, SYMBOL_DIGITS);
   if(tick_size > 0.0)
      return NormalizeDouble(MathRound(price / tick_size) * tick_size, digits);
   return NormalizeDouble(price, digits);
  }

double FloorVolume(const double vol)
  {
   double v_min  = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MIN);
   double v_step = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_STEP);
   double v_max  = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MAX);
   if(v_step <= 0.0) v_step = 0.01;
   double out = MathFloor((vol + 1e-12) / v_step) * v_step;
   if(out > v_max) out = v_max;
   if(out < v_min) return 0.0;
   return NormalizeDouble(out, 2);
  }

void ConfigureFillingMode()
  {
   long filling = SymbolInfoInteger(_Symbol, SYMBOL_FILLING_MODE);
   if((filling & SYMBOL_FILLING_IOC) == SYMBOL_FILLING_IOC)
      g_trade.SetTypeFilling(ORDER_FILLING_IOC);
   else if((filling & SYMBOL_FILLING_FOK) == SYMBOL_FILLING_FOK)
      g_trade.SetTypeFilling(ORDER_FILLING_FOK);
   else
      g_trade.SetTypeFilling(ORDER_FILLING_RETURN);
  }

double HashString48(const string s)
  {
   ulong h = (ulong)1469598103934665603;
   int len = StringLen(s);
   for(int i = 0; i < len; i++)
     {
      h ^= (ulong)StringGetCharacter(s, i);
      h *= (ulong)1099511628211;
     }
   h &= (ulong)0x0000FFFFFFFFFFFF;
   if(h == 0) h = 1;
   return (double)h;
  }

bool IsSignalSeen(const double h)
  {
   int n = ArraySize(g_seen_sig_hashes);
   for(int i = 0; i < n; i++)
      if(g_seen_sig_hashes[i] == h) return true;
   return false;
  }

void MarkSignalSeen(const double h)
  {
   int n = ArraySize(g_seen_sig_hashes);
   if(n >= 200)
     {
      for(int i = 1; i < n; i++) g_seen_sig_hashes[i - 1] = g_seen_sig_hashes[i];
      g_seen_sig_hashes[n - 1] = h;
     }
   else
     {
      ArrayResize(g_seen_sig_hashes, n + 1);
      g_seen_sig_hashes[n] = h;
     }
  }

string GvKey(const string name) { return "BN_" + name + "_" + IntegerToString(InpMagicNumber); }
string Tp1DoneKey(const ulong ticket) { return "BN_TP1_" + IntegerToString((long)ticket); }
string Tp2DoneKey(const ulong ticket) { return "BN_TP2_" + IntegerToString((long)ticket); }
string Tp1BankedKey(const string prefix) { return "BN_BK_" + DoubleToString(HashString48(prefix), 0); }

int CountOpenPositionsForPrefix(const string prefix)
  {
   int count = 0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      if(g_pos.SelectByIndex(i) && g_pos.Symbol() == _Symbol && g_pos.Magic() == InpMagicNumber)
         if(StringFind(g_pos.Comment(), prefix) == 0) count++;
     }
   return count;
  }

void SaveRiskState()
  {
   GlobalVariableSet(GvKey("DOY"),    (double)g_last_day_of_year);
   GlobalVariableSet(GvKey("DAYEQ"),  g_daily_start_eq);
   GlobalVariableSet(GvKey("PEAK"),   g_daily_peak_bal);
   GlobalVariableSet(GvKey("HALT"),   g_daily_halt ? 1.0 : 0.0);
   GlobalVariableSet(GvKey("PAUSE"),  g_paused_by_user ? 1.0 : 0.0);
   if(g_last_cmd_hash > 0.0) GlobalVariableSet(GvKey("CMDH"), g_last_cmd_hash);
   if(g_last_cmd_ts > 0)     GlobalVariableSet(GvKey("CMDTS"), (double)g_last_cmd_ts);
  }

void LoadRiskState()
  {
   if(GlobalVariableCheck(GvKey("DOY")))   g_last_day_of_year = (int)MathRound(GlobalVariableGet(GvKey("DOY")));
   if(GlobalVariableCheck(GvKey("DAYEQ"))) g_daily_start_eq   = GlobalVariableGet(GvKey("DAYEQ"));
   if(GlobalVariableCheck(GvKey("PEAK")))  g_daily_peak_bal   = GlobalVariableGet(GvKey("PEAK"));
   if(GlobalVariableCheck(GvKey("HALT")))  g_daily_halt       = (GlobalVariableGet(GvKey("HALT")) >= 0.5);
   if(GlobalVariableCheck(GvKey("PAUSE"))) g_paused_by_user   = (GlobalVariableGet(GvKey("PAUSE")) >= 0.5);
   if(GlobalVariableCheck(GvKey("CMDH")))  g_last_cmd_hash    = GlobalVariableGet(GvKey("CMDH"));
   if(GlobalVariableCheck(GvKey("CMDTS"))) g_last_cmd_ts      = (long)MathRound(GlobalVariableGet(GvKey("CMDTS")));
  }

void SaveActiveSignals()
  {
   string out = "";
   int n = ArraySize(g_signals);
   for(int i = 0; i < n; i++)
     {
      out += StringFormat("%s,%s,%s,%I64d,%.5f,%.5f,%.5f,%.5f,%.5f,%d\n",
                          g_signals[i].prefix,
                          g_signals[i].direction,
                          g_signals[i].invalidate_on,
                          g_signals[i].expires_at,
                          g_signals[i].sl_price,
                          g_signals[i].tp1_price,
                          g_signals[i].tp2_price,
                          g_signals[i].tp3_price,
                          g_signals[i].zone_start,
                          g_signals[i].zone_hit);
     }
   WriteCommonUtf8File(g_active_csv_path, out);
  }

void LoadActiveSignals()
  {
   ArrayResize(g_signals, 0);
   string content = "";
   if(!ReadCommonUtf8File(g_active_csv_path, content))
      return;
   string lines[];
   int count = StringSplit(content, '\n', lines);
   for(int i = 0; i < count; i++)
     {
      string ln = lines[i];
      StringTrimRight(ln);
      StringTrimLeft(ln);
      if(StringLen(ln) == 0) continue;
      string cols[];
      int ncols = StringSplit(ln, ',', cols);
      if(ncols >= 8)
        {
         int idx = ArraySize(g_signals);
         ArrayResize(g_signals, idx + 1);
         g_signals[idx].prefix        = cols[0];
         g_signals[idx].direction     = cols[1];
         g_signals[idx].invalidate_on = cols[2];
         g_signals[idx].expires_at    = StringToInteger(cols[3]);
         g_signals[idx].sl_price      = StringToDouble(cols[4]);
         g_signals[idx].tp1_price     = StringToDouble(cols[5]);
         g_signals[idx].tp2_price     = StringToDouble(cols[6]);
         g_signals[idx].tp3_price     = StringToDouble(cols[7]);
         g_signals[idx].zone_start    = (ncols >= 9)  ? StringToDouble(cols[8]) : 0.0;
         g_signals[idx].zone_hit      = (ncols >= 10) ? (int)StringToInteger(cols[9]) : 0;
        }
     }
  }

void UpsertActiveSignal(const ActiveVipSignal &sig)
  {
   int n = ArraySize(g_signals);
   for(int i = 0; i < n; i++)
     {
      if(g_signals[i].prefix == sig.prefix)
        {
         g_signals[i] = sig;
         SaveActiveSignals();
         return;
        }
     }
   ArrayResize(g_signals, n + 1);
   g_signals[n] = sig;
   SaveActiveSignals();
  }

int FindSignalByComment(const string comment)
  {
   int n = ArraySize(g_signals);
   for(int i = 0; i < n; i++)
     {
      if(StringLen(g_signals[i].prefix) > 0 && StringFind(comment, g_signals[i].prefix) == 0)
         return i;
     }
   return -1;
  }

bool PrefixHasOrdersOrPositions(const string prefix)
  {
   for(int i = OrdersTotal() - 1; i >= 0; i--)
     {
      if(g_ord.SelectByIndex(i) && g_ord.Symbol() == _Symbol && g_ord.Magic() == InpMagicNumber)
         if(StringFind(g_ord.Comment(), prefix) == 0) return true;
     }
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      if(g_pos.SelectByIndex(i) && g_pos.Symbol() == _Symbol && g_pos.Magic() == InpMagicNumber)
         if(StringFind(g_pos.Comment(), prefix) == 0) return true;
     }
   return false;
  }

//+------------------------------------------------------------------+
//| Risk checks: Triple-tier daily halt + Friday pre-close flatten   |
//+------------------------------------------------------------------+
void UpdateDailyRisk()
  {
   MqlDateTime dt;
   TimeGMT(dt);
   double eq  = AccountInfoDouble(ACCOUNT_EQUITY);
   double bal = AccountInfoDouble(ACCOUNT_BALANCE);

   if(g_last_day_of_year != dt.day_of_year || g_daily_start_eq <= 0.0)
     {
      g_last_day_of_year = dt.day_of_year;
      g_daily_start_eq   = MathMax(eq, bal);
      g_daily_peak_bal   = bal;
      g_daily_halt       = false;
      SaveRiskState();
      return;
     }

   if(bal > g_daily_peak_bal)
     {
      g_daily_peak_bal = bal;
      SaveRiskState();
     }

   if(g_daily_halt || g_daily_start_eq <= 0.0)
      return;

   double realized_loss_pct = ((g_daily_start_eq - bal) / g_daily_start_eq) * 100.0;
   double float_loss_pct    = ((g_daily_start_eq - eq) / g_daily_start_eq) * 100.0;
   double giveback_pct      = (g_daily_peak_bal > 0.0)
                              ? ((g_daily_peak_bal - bal) / g_daily_peak_bal) * 100.0
                              : 0.0;

   if(InpMaxDailyLossPct > 0.0 && realized_loss_pct >= InpMaxDailyLossPct)
     {
      g_daily_halt = true;
      g_last_status = StringFormat("HALT: Realized loss %.1f%%", realized_loss_pct);
      CancelPendingByTag("");
      SaveRiskState();
     }
   else if(InpEmergencyFloatLossPct > 0.0 && float_loss_pct >= InpEmergencyFloatLossPct)
     {
      g_daily_halt = true;
      g_last_status = StringFormat("HALT: Float DD %.1f%%", float_loss_pct);
      ClosePositionsByTag("");
      CancelPendingByTag("");
      SaveRiskState();
     }
   else if(InpPeakGivebackHaltPct > 0.0 && giveback_pct >= InpPeakGivebackHaltPct)
     {
      g_daily_halt = true;
      g_last_status = StringFormat("HALT: Peak giveback %.1f%%", giveback_pct);
      CancelPendingByTag("");
      SaveRiskState();
     }
  }

void CheckFridayFlatten()
  {
   if(InpFridayFlattenHourUTC < 0) return;
   MqlDateTime dt;
   TimeGMT(dt);
   if(dt.day_of_week == 5)
     {
      int cur_min = dt.hour * 60 + dt.min;
      int tgt_min = InpFridayFlattenHourUTC * 60 + InpFridayFlattenMinUTC;
      if(cur_min >= tgt_min)
        {
         CancelPendingByTag("");
         ClosePositionsByTag("");
        }
     }
  }

//+------------------------------------------------------------------+
//| Order management helpers                                         |
//+------------------------------------------------------------------+
void CancelPendingByTag(const string tag)
  {
   for(int i = OrdersTotal() - 1; i >= 0; i--)
     {
      if(!g_ord.SelectByIndex(i)) continue;
      if(g_ord.Symbol() != _Symbol || g_ord.Magic() != InpMagicNumber) continue;
      if(StringLen(tag) > 0 && StringFind(g_ord.Comment(), tag) < 0) continue;
      ulong ticket = g_ord.Ticket();
      g_trade.OrderDelete(ticket);
     }
  }

void ClosePositionsByTag(const string tag)
  {
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      if(!g_pos.SelectByIndex(i)) continue;
      if(g_pos.Symbol() != _Symbol || g_pos.Magic() != InpMagicNumber) continue;
      if(StringLen(tag) > 0 && StringFind(g_pos.Comment(), tag) < 0) continue;
      g_trade.PositionClose(g_pos.Ticket());
     }
  }

void MoveAllToBE()
  {
   double ask = SymbolInfoDouble(_Symbol, SYMBOL_ASK);
   double bid = SymbolInfoDouble(_Symbol, SYMBOL_BID);
   double stops_dist = SymbolInfoInteger(_Symbol, SYMBOL_TRADE_STOPS_LEVEL) * _Point;

   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      if(!g_pos.SelectByIndex(i)) continue;
      if(g_pos.Symbol() != _Symbol || g_pos.Magic() != InpMagicNumber) continue;
      double open_px = g_pos.PriceOpen();
      double cur_sl  = g_pos.StopLoss();
      double cur_tp  = g_pos.TakeProfit();
      if(g_pos.PositionType() == POSITION_TYPE_BUY)
        {
         double target_sl = NormPrice(open_px + InpPostTP1_BE_USD);
         if(target_sl < bid - stops_dist && (cur_sl == 0.0 || target_sl > cur_sl + 0.05))
            g_trade.PositionModify(g_pos.Ticket(), target_sl, cur_tp);
        }
      else
        {
         double target_sl = NormPrice(open_px - InpPostTP1_BE_USD);
         if(target_sl > ask + stops_dist && (cur_sl == 0.0 || target_sl < cur_sl - 0.05))
            g_trade.PositionModify(g_pos.Ticket(), target_sl, cur_tp);
        }
     }
  }

//+------------------------------------------------------------------+
//| Place one pyramid layer (pending limit or single chase market)   |
//+------------------------------------------------------------------+
bool PlaceLayer(const bool is_buy,
                const double price,
                const double lot,
                const double sl,
                const double tp,
                const datetime exp_time,
                const string comment,
                bool &used_market_layer)
  {
   double norm_lot = FloorVolume(lot);
   if(norm_lot <= 0.0) return false;

   double ask = SymbolInfoDouble(_Symbol, SYMBOL_ASK);
   double bid = SymbolInfoDouble(_Symbol, SYMBOL_BID);
   double stops_dist = SymbolInfoInteger(_Symbol, SYMBOL_TRADE_STOPS_LEVEL) * _Point;
   double norm_px = NormPrice(price);
   double norm_sl = NormPrice(sl);
   double norm_tp = (tp > 0.0) ? NormPrice(tp) : 0.0;

   if(is_buy)
     {
      if(norm_px < ask - stops_dist)
        {
         ENUM_ORDER_TYPE_TIME ett = (exp_time > TimeCurrent()) ? ORDER_TIME_SPECIFIED : ORDER_TIME_GTC;
         return g_trade.BuyLimit(norm_lot, norm_px, _Symbol, norm_sl, norm_tp, ett, exp_time, comment);
        }
      // Price already dipped to or past layer: allow at most 1 market entry if close
      if(!used_market_layer && MathAbs(ask - norm_px) <= InpMaxZoneChaseUSD && ask > norm_sl + stops_dist)
        {
         used_market_layer = true;
         return g_trade.Buy(norm_lot, _Symbol, ask, norm_sl, norm_tp, comment);
        }
     }
   else
     {
      if(norm_px > bid + stops_dist)
        {
         ENUM_ORDER_TYPE_TIME ett = (exp_time > TimeCurrent()) ? ORDER_TIME_SPECIFIED : ORDER_TIME_GTC;
         return g_trade.SellLimit(norm_lot, norm_px, _Symbol, norm_sl, norm_tp, ett, exp_time, comment);
        }
      if(!used_market_layer && MathAbs(norm_px - bid) <= InpMaxZoneChaseUSD && bid < norm_sl - stops_dist)
        {
         used_market_layer = true;
         return g_trade.Sell(norm_lot, _Symbol, bid, norm_sl, norm_tp, comment);
        }
     }
   return false;
  }

//+------------------------------------------------------------------+
//| Consume queued signal JSON files from signals/*.json             |
//+------------------------------------------------------------------+
bool ProcessSignalInbox()
  {
   string fname = "";
   long search = FileFindFirst(g_signals_dir + "\\*.json", fname, FILE_COMMON);
   if(search == INVALID_HANDLE)
      return false;

   string files[];
   do
     {
      int flen = StringLen(fname);
      if(flen > 5 && StringSubstr(fname, flen - 5) == ".json")
        {
         int idx = ArraySize(files);
         ArrayResize(files, idx + 1);
         files[idx] = fname;
        }
     }
   while(FileFindNext(search, fname));
   FileFindClose(search);

   bool acted = false;
   for(int i = 0; i < ArraySize(files); i++)
     {
      string rel_path = g_signals_dir + "\\" + files[i];
      string json = "";
      if(!ReadCommonUtf8File(rel_path, json))
         continue;
      FileDelete(rel_path, FILE_COMMON);
      ExecuteSignalJson(json);
      acted = true;
     }
   return acted;
  }

void ExecuteSignalJson(const string json)
  {
   string sig_id = "", group_code = "", direction = "", invalidate_on = "TP3", prefix = "";
   long gen_at = 0, expires_at = 0, blackout_until = 0;
   double sl = 0.0, tp1 = 0.0, tp2 = 0.0, tp3 = 0.0, zone_start = 0.0, est_risk_pct = 0.0;
   double lp[5], ll[5];
   double cicil_px = 0.0, cicil_lot = 0.0;

   JsonGetString(json, "signal_id", sig_id, "");
   JsonGetString(json, "group_code", group_code, "G1");
   JsonGetString(json, "direction", direction, "");
   JsonGetString(json, "invalidate_on", invalidate_on, "TP3");
   JsonGetString(json, "comment_prefix", prefix, "");
   JsonGetLong(json, "generated_at_unix", gen_at, 0);
   JsonGetLong(json, "expires_at_unix", expires_at, 0);
   JsonGetLong(json, "blackout_until_unix", blackout_until, 0);
   JsonGetDouble(json, "zone_start", zone_start, 0.0);
   JsonGetDouble(json, "sl_price", sl, 0.0);
   JsonGetDouble(json, "tp1_price", tp1, 0.0);
   JsonGetDouble(json, "tp2_price", tp2, 0.0);
   JsonGetDouble(json, "tp3_price", tp3, 0.0);
   JsonGetDouble(json, "estimated_risk_pct", est_risk_pct, 0.0);
   JsonGetDouble(json, "cicil_price", cicil_px, 0.0);
   JsonGetDouble(json, "cicil_lot", cicil_lot, 0.0);

   for(int k = 0; k < 5; k++)
     {
      string pk = StringFormat("layer%d_price", k + 1);
      string lk = StringFormat("layer%d_lot", k + 1);
      JsonGetDouble(json, pk, lp[k], 0.0);
      JsonGetDouble(json, lk, ll[k], 0.0);
     }

   if(StringLen(sig_id) == 0 || (direction != "BUY" && direction != "SELL") || sl <= 0.0 || tp1 <= 0.0)
     {
      Print("[BrandNew-VIP] Ignored malformed signal JSON.");
      return;
     }

   double h = HashString48(sig_id);
   if(IsSignalSeen(h))
     {
      PrintFormat("[BrandNew-VIP] Duplicate signal ignored: %s", sig_id);
      return;
     }
   MarkSignalSeen(h);

   long now_utc = (long)TimeGMT();
   if(blackout_until > g_blackout_until) g_blackout_until = blackout_until;
   if(expires_at > 0 && now_utc >= expires_at)
     {
      PrintFormat("[BrandNew-VIP] Signal expired: %s", sig_id);
      return;
     }
   if(g_paused_by_user || g_daily_halt)
     {
      PrintFormat("[BrandNew-VIP] Signal blocked (paused=%s halt=%s): %s",
                  g_paused_by_user ? "true" : "false", g_daily_halt ? "true" : "false", sig_id);
      return;
     }
   if(g_blackout_until > now_utc)
     {
      PrintFormat("[BrandNew-VIP] Signal blocked by HMR blackout: %s", sig_id);
      return;
     }
   if(InpMaxRiskPerSignalPct > 0.0 && est_risk_pct > InpMaxRiskPerSignalPct + 1.0)
     {
      PrintFormat("[BrandNew-VIP] Signal blocked: risk %.2f%% > safety cap %.2f%%",
                  est_risk_pct, InpMaxRiskPerSignalPct + 1.0);
      return;
     }

   double spread = SymbolInfoDouble(_Symbol, SYMBOL_ASK) - SymbolInfoDouble(_Symbol, SYMBOL_BID);
   if(spread > InpMaxSpreadUSD)
     {
      PrintFormat("[BrandNew-VIP] Signal %s skipped: spread %.2f > %.2f", sig_id, spread, InpMaxSpreadUSD);
      return;
     }

   if(!TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) || !MQLInfoInteger(MQL_TRADE_ALLOWED))
     {
      Print("[BrandNew-VIP] Algo trading disabled in MT5 terminal.");
      return;
     }

   bool is_buy = (direction == "BUY");
   double runner_tp = (tp3 > 0.0) ? tp3 : ((tp2 > 0.0) ? tp2 : tp1);
   datetime exp_time = (expires_at > now_utc) ? (datetime)(TimeCurrent() + MathMax(60L, expires_at - now_utc)) : 0;

   int placed = 0;
   bool used_market = false;
   if(cicil_px > 0.0 && cicil_lot > 0.0)
     {
      string c_comment = prefix + "_LC";
      if(PlaceLayer(is_buy, cicil_px, cicil_lot, sl, runner_tp, exp_time, c_comment, used_market))
         placed++;
     }
   for(int k = 0; k < 5; k++)
     {
      if(lp[k] <= 0.0 || ll[k] <= 0.0) continue;
      string l_comment = prefix + "_L" + IntegerToString(k + 1);
      if(PlaceLayer(is_buy, lp[k], ll[k], sl, runner_tp, exp_time, l_comment, used_market))
         placed++;
     }

   if(placed > 0)
     {
      ActiveVipSignal meta;
      meta.prefix        = prefix;
      meta.direction     = direction;
      meta.invalidate_on = invalidate_on;
      meta.expires_at    = expires_at;
      meta.sl_price      = sl;
      meta.tp1_price     = tp1;
      meta.tp2_price     = tp2;
      meta.tp3_price     = tp3;
      meta.zone_start    = zone_start;
      meta.zone_hit      = (used_market || CountOpenPositionsForPrefix(prefix) > 0) ? 1 : 0;
      UpsertActiveSignal(meta);
      g_last_status = StringFormat("%s %s (%d orders)", group_code, direction, placed);
      PrintFormat("[BrandNew-VIP] Placed %d layer(s) for %s (%s %s).", placed, sig_id, group_code, direction);
     }
   else
     {
      g_last_status = StringFormat("%s %s (0 placed)", group_code, direction);
     }
  }

//+------------------------------------------------------------------+
//| Poll remote control commands from ea_command.json                |
//+------------------------------------------------------------------+
bool ProcessRemoteCommand()
  {
   string json = "";
   if(!ReadCommonUtf8File(g_command_path, json))
      return false;

   string cmd_id = "", action = "", target_tag = "";
   long issued_at = 0;
   JsonGetString(json, "command_id", cmd_id, "");
   JsonGetString(json, "action", action, "");
   JsonGetString(json, "target_tag", target_tag, "");
   JsonGetLong(json, "issued_at_unix", issued_at, 0);

   if(StringLen(cmd_id) == 0 || StringLen(action) == 0)
      return false;

   double h = HashString48(cmd_id);
   if(h == g_last_cmd_hash)
      return false;
   if(issued_at > 0 && ((long)TimeGMT() - issued_at) > 120)
      return false;

   g_last_cmd_hash = h;
   g_last_cmd_ts   = issued_at;
   SaveRiskState();

   if(action == "PAUSE")              { g_paused_by_user = true; g_last_status = "PAUSED"; SaveRiskState(); }
   else if(action == "RESUME")        { g_paused_by_user = false; g_last_status = "ACTIVE"; SaveRiskState(); }
   else if(action == "CLOSE_ALL")     { CancelPendingByTag(""); ClosePositionsByTag(""); g_last_status = "CLOSED ALL"; }
   else if(action == "CANCEL_PENDING"){ CancelPendingByTag(target_tag); g_last_status = "CANCEL PENDING"; }
   else if(action == "MOVE_BE_NOW")   { MoveAllToBE(); g_last_status = "MOVED BE+"; }
   else if(action == "UNLOCK_HALT")   { g_daily_halt = false; g_last_status = "HALT UNLOCKED"; SaveRiskState(); }
   else if(action == "CANCEL_SIGNAL") { CancelPendingByTag(target_tag); g_last_status = "CANCEL " + target_tag; }
   else if(action == "CLOSE_GROUP")   { CancelPendingByTag(target_tag); ClosePositionsByTag(target_tag); g_last_status = "CLOSE " + target_tag; }
   return true;
  }

//+------------------------------------------------------------------+
//| Per-tick SOP TP1 partial, BE+, TP2 lock, trail, and invalidation |
//+------------------------------------------------------------------+
void ManageVipSignalsAndPositions()
  {
   double ask = SymbolInfoDouble(_Symbol, SYMBOL_ASK);
   double bid = SymbolInfoDouble(_Symbol, SYMBOL_BID);
   double stops_dist = SymbolInfoInteger(_Symbol, SYMBOL_TRADE_STOPS_LEVEL) * _Point;
   double v_min = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MIN);
   long now_utc = (long)TimeGMT();

   // 1. Auto-invalidate unfilled pending orders (TP1/TP3 rule applies ONLY after zone is hit!)
   bool signals_dirty = false;
   for(int i = ArraySize(g_signals) - 1; i >= 0; i--)
     {
      ActiveVipSignal s = g_signals[i];
      bool is_buy = (s.direction == "BUY");

      if(s.zone_hit == 0)
        {
         bool touched = (CountOpenPositionsForPrefix(s.prefix) > 0) ||
                        (s.zone_start > 0.0 && ((is_buy && ask <= s.zone_start) || (!is_buy && bid >= s.zone_start)));
         if(touched)
           {
            g_signals[i].zone_hit = 1;
            s.zone_hit = 1;
            signals_dirty = true;
           }
        }

      bool invalid = false;
      if(s.expires_at > 0 && now_utc >= s.expires_at) invalid = true;
      else if(is_buy && bid <= s.sl_price) invalid = true;
      else if(!is_buy && ask >= s.sl_price) invalid = true;
      else if(s.zone_hit == 1 && s.invalidate_on == "TP1" && ((is_buy && bid >= s.tp1_price) || (!is_buy && ask <= s.tp1_price))) invalid = true;
      else if(s.zone_hit == 1 && s.invalidate_on == "TP3" && s.tp3_price > 0.0 && ((is_buy && bid >= s.tp3_price) || (!is_buy && ask <= s.tp3_price))) invalid = true;

      if(invalid)
         CancelPendingByTag(s.prefix);
     }
   if(signals_dirty) SaveActiveSignals();

   // 2. Manage open positions (TP1 partial close + BE+, TP2 SL lock, runner trail)
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      if(!g_pos.SelectByIndex(i)) continue;
      if(g_pos.Symbol() != _Symbol || g_pos.Magic() != InpMagicNumber) continue;

      int sidx = FindSignalByComment(g_pos.Comment());
      if(sidx < 0) continue;
      ActiveVipSignal s = g_signals[sidx];
      bool is_buy = (g_pos.PositionType() == POSITION_TYPE_BUY);
      ulong ticket = g_pos.Ticket();
      double open_px = g_pos.PriceOpen();
      double cur_sl  = g_pos.StopLoss();
      double cur_tp  = g_pos.TakeProfit();
      double vol     = g_pos.Volume();

      bool tp1_done = GlobalVariableCheck(Tp1DoneKey(ticket)) && GlobalVariableGet(Tp1DoneKey(ticket)) >= 0.5;
      bool tp1_hit  = is_buy ? (bid >= s.tp1_price) : (ask <= s.tp1_price);

      if(!tp1_done && tp1_hit)
        {
         double half_vol = FloorVolume(vol * 0.5);
         if(vol < v_min * 2.0)
           {
            bool already_banked = GlobalVariableCheck(Tp1BankedKey(s.prefix)) && GlobalVariableGet(Tp1BankedKey(s.prefix)) >= 0.5;
            if(InpBankOneLayerAtTP1 && !already_banked && CountOpenPositionsForPrefix(s.prefix) >= 2)
              {
               g_trade.PositionClose(ticket);
               GlobalVariableSet(Tp1BankedKey(s.prefix), 1.0);
               GlobalVariableSet(Tp1DoneKey(ticket), 1.0);
               continue;
              }
            if(InpCloseUnsplittableAtTP1 && !already_banked)
              {
               g_trade.PositionClose(ticket);
               GlobalVariableSet(Tp1DoneKey(ticket), 1.0);
               continue;
              }
           }
         else if(half_vol >= v_min)
           {
            g_trade.PositionClosePartial(ticket, half_vol);
           }

         double be_sl = NormPrice(is_buy ? (open_px + InpPostTP1_BE_USD) : (open_px - InpPostTP1_BE_USD));
         if((is_buy && be_sl < bid - stops_dist && (cur_sl == 0.0 || be_sl > cur_sl + 0.02)) ||
            (!is_buy && be_sl > ask + stops_dist && (cur_sl == 0.0 || be_sl < cur_sl - 0.02)))
            g_trade.PositionModify(ticket, be_sl, cur_tp);

         GlobalVariableSet(Tp1DoneKey(ticket), 1.0);
         tp1_done = true;
         cur_sl = be_sl;
        }

      if(tp1_done)
        {
         // TP2 lock -> move SL to TP1
         bool tp2_done = GlobalVariableCheck(Tp2DoneKey(ticket)) && GlobalVariableGet(Tp2DoneKey(ticket)) >= 0.5;
         if(!tp2_done && s.tp2_price > 0.0 && ((is_buy && bid >= s.tp2_price) || (!is_buy && ask <= s.tp2_price)))
           {
            double lock_sl = NormPrice(s.tp1_price);
            if((is_buy && lock_sl < bid - stops_dist && (cur_sl == 0.0 || lock_sl > cur_sl + 0.05)) ||
               (!is_buy && lock_sl > ask + stops_dist && (cur_sl == 0.0 || lock_sl < cur_sl - 0.05)))
              {
               g_trade.PositionModify(ticket, lock_sl, cur_tp);
               cur_sl = lock_sl;
              }
            GlobalVariableSet(Tp2DoneKey(ticket), 1.0);
           }

         // Runner trail
         if(InpRunnerTrailUSD > 0.0)
           {
            if(is_buy)
              {
               double trail_sl = NormPrice(bid - InpRunnerTrailUSD);
               if(trail_sl < bid - stops_dist && trail_sl > open_px + InpPostTP1_BE_USD && trail_sl > cur_sl + InpRunnerTrailStepUSD)
                  g_trade.PositionModify(ticket, trail_sl, cur_tp);
              }
            else
              {
               double trail_sl = NormPrice(ask + InpRunnerTrailUSD);
               if(trail_sl > ask + stops_dist && trail_sl < open_px - InpPostTP1_BE_USD && (cur_sl == 0.0 || trail_sl < cur_sl - InpRunnerTrailStepUSD))
                  g_trade.PositionModify(ticket, trail_sl, cur_tp);
              }
           }
        }
     }

   // 3. Garbage-collect finished signals with no remaining orders or positions
   bool changed = false;
   for(int i = ArraySize(g_signals) - 1; i >= 0; i--)
     {
      if(g_signals[i].expires_at > 0 && now_utc > g_signals[i].expires_at + 3600)
        {
         if(!PrefixHasOrdersOrPositions(g_signals[i].prefix))
           {
            int last = ArraySize(g_signals) - 1;
            if(i != last) g_signals[i] = g_signals[last];
            ArrayResize(g_signals, last);
            changed = true;
           }
        }
     }
   if(changed) SaveActiveSignals();
  }

//+------------------------------------------------------------------+
//| Serialize ea_state.json for Python orchestrator & journal        |
//+------------------------------------------------------------------+
void WriteEaStateJson()
  {
   double ask = SymbolInfoDouble(_Symbol, SYMBOL_ASK);
   double bid = SymbolInfoDouble(_Symbol, SYMBOL_BID);
   double spread = ask - bid;
   double tick_val  = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_VALUE);
   double tick_size = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_SIZE);
   double vol_min   = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MIN);
   double vol_step  = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_STEP);
   double vol_max   = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MAX);
   string currency  = AccountInfoString(ACCOUNT_CURRENCY);

   string pos_json = "[";
   bool first = true;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      if(!g_pos.SelectByIndex(i)) continue;
      if(g_pos.Symbol() != _Symbol || g_pos.Magic() != InpMagicNumber) continue;
      if(!first) pos_json += ",";
      first = false;
      pos_json += StringFormat(
         "{\"ticket\":%I64u,\"symbol\":\"%s\",\"type\":\"%s\",\"volume\":%.2f,\"open_price\":%.5f,\"sl\":%.5f,\"tp\":%.5f,\"profit\":%.2f,\"comment\":\"%s\",\"opened_at_unix\":%I64d}",
         g_pos.Ticket(),
         JsonEscape(g_pos.Symbol()),
         g_pos.PositionType() == POSITION_TYPE_BUY ? "BUY" : "SELL",
         g_pos.Volume(),
         g_pos.PriceOpen(),
         g_pos.StopLoss(),
         g_pos.TakeProfit(),
         g_pos.Profit(),
         JsonEscape(g_pos.Comment()),
         (long)g_pos.Time());
     }
   pos_json += "]";

   string ord_json = "[";
   first = true;
   for(int i = OrdersTotal() - 1; i >= 0; i--)
     {
      if(!g_ord.SelectByIndex(i)) continue;
      if(g_ord.Symbol() != _Symbol || g_ord.Magic() != InpMagicNumber) continue;
      if(!first) ord_json += ",";
      first = false;
      string otype = EnumToString(g_ord.OrderType());
      ord_json += StringFormat(
         "{\"ticket\":%I64u,\"symbol\":\"%s\",\"type\":\"%s\",\"volume\":%.2f,\"price\":%.5f,\"sl\":%.5f,\"tp\":%.5f,\"comment\":\"%s\",\"expires_at_unix\":%I64d}",
         g_ord.Ticket(),
         JsonEscape(g_ord.Symbol()),
         JsonEscape(otype),
         g_ord.VolumeCurrent(),
         g_ord.PriceOpen(),
         g_ord.StopLoss(),
         g_ord.TakeProfit(),
         JsonEscape(g_ord.Comment()),
         (long)g_ord.TimeExpiration());
     }
   ord_json += "]";

   string deals_json = "[";
   first = true;
   datetime to_t = TimeCurrent() + 60;
   datetime from_t = to_t - 7 * 86400;
   if(HistorySelect(from_t, to_t))
     {
      int total = HistoryDealsTotal();
      int emitted = 0;
      for(int i = total - 1; i >= 0 && emitted < 40; i--)
        {
         ulong d_ticket = HistoryDealGetTicket(i);
         if(d_ticket == 0) continue;
         if(HistoryDealGetInteger(d_ticket, DEAL_MAGIC) != InpMagicNumber) continue;
         if(HistoryDealGetString(d_ticket, DEAL_SYMBOL) != _Symbol) continue;
         long entry_type = HistoryDealGetInteger(d_ticket, DEAL_ENTRY);
         if(entry_type != DEAL_ENTRY_OUT && entry_type != DEAL_ENTRY_OUT_BY) continue;
         if(!first) deals_json += ",";
         first = false;
         emitted++;
         long d_type = HistoryDealGetInteger(d_ticket, DEAL_TYPE);
         deals_json += StringFormat(
            "{\"ticket\":%I64d,\"deal_ticket\":%I64u,\"symbol\":\"%s\",\"type\":\"%s\",\"volume\":%.2f,\"close_price\":%.5f,\"profit\":%.2f,\"swap\":%.2f,\"commission\":%.2f,\"fee\":%.2f,\"closed_at_unix\":%I64d,\"comment\":\"%s\"}",
            HistoryDealGetInteger(d_ticket, DEAL_POSITION_ID),
            d_ticket,
            JsonEscape(_Symbol),
            d_type == DEAL_TYPE_SELL ? "BUY" : "SELL",
            HistoryDealGetDouble(d_ticket, DEAL_VOLUME),
            HistoryDealGetDouble(d_ticket, DEAL_PRICE),
            HistoryDealGetDouble(d_ticket, DEAL_PROFIT),
            HistoryDealGetDouble(d_ticket, DEAL_SWAP),
            HistoryDealGetDouble(d_ticket, DEAL_COMMISSION),
            HistoryDealGetDouble(d_ticket, DEAL_FEE),
            HistoryDealGetInteger(d_ticket, DEAL_TIME),
            JsonEscape(HistoryDealGetString(d_ticket, DEAL_COMMENT)));
        }
     }
   deals_json += "]";

   string json = StringFormat(
      "{\"updated_at_unix\":%I64d,\"symbol\":\"%s\",\"currency\":\"%s\",\"balance\":%.2f,\"equity\":%.2f,\"daily_start_equity\":%.2f,\"daily_peak_balance\":%.2f,\"daily_halt\":%s,\"paused\":%s,\"bid\":%.5f,\"ask\":%.5f,\"spread_usd\":%.3f,\"tick_value\":%.5f,\"tick_size\":%.6f,\"vol_min\":%.2f,\"vol_step\":%.2f,\"vol_max\":%.2f,\"open_positions\":%s,\"pending_orders\":%s,\"closed_deals\":%s}",
      (long)TimeGMT(),
      JsonEscape(_Symbol),
      JsonEscape(currency),
      AccountInfoDouble(ACCOUNT_BALANCE),
      AccountInfoDouble(ACCOUNT_EQUITY),
      g_daily_start_eq,
      g_daily_peak_bal,
      g_daily_halt ? "true" : "false",
      g_paused_by_user ? "true" : "false",
      bid, ask, spread,
      tick_val, tick_size,
      vol_min, vol_step, vol_max,
      pos_json, ord_json, deals_json);

   WriteCommonUtf8File(g_state_path, json);
  }

void UpdateHud()
  {
   string hud = StringFormat(
      "BrandNew-LearningX VIP Copier | Magic: %I64d\n"
      "State: %s | Halt: %s | Active Signals: %d\n"
      "Equity: %.2f %s | Spread: $%.2f\n"
      "Last: %s",
      InpMagicNumber,
      g_paused_by_user ? "PAUSED" : "ACTIVE",
      g_daily_halt ? "YES" : "NO",
      ArraySize(g_signals),
      AccountInfoDouble(ACCOUNT_EQUITY),
      AccountInfoString(ACCOUNT_CURRENCY),
      SymbolInfoDouble(_Symbol, SYMBOL_ASK) - SymbolInfoDouble(_Symbol, SYMBOL_BID),
      g_last_status);
   Comment(hud);
  }

//+------------------------------------------------------------------+
//| MT5 Lifecycle                                                    |
//+------------------------------------------------------------------+
int OnInit()
  {
   g_signals_dir     = InpBridgeFolder + "\\signals";
   g_command_path    = InpBridgeFolder + "\\ea_command.json";
   g_state_path      = InpBridgeFolder + "\\ea_state.json";
   g_active_csv_path = InpBridgeFolder + "\\active_signals.csv";

   FolderCreate(InpBridgeFolder, FILE_COMMON);
   FolderCreate(g_signals_dir, FILE_COMMON);

   g_trade.SetExpertMagicNumber(InpMagicNumber);
   g_trade.SetDeviationInPoints(50);
   ConfigureFillingMode();

   LoadRiskState();
   LoadActiveSignals();
   UpdateDailyRisk();
   WriteEaStateJson();
   UpdateHud();
   g_last_state_ms = GetTickCount64();

   int poll_ms = MathMax(200, MathMin(2000, InpPollIntervalMs));
   EventSetMillisecondTimer(poll_ms);
   PrintFormat("[BrandNew-VIP] Initialized on %s (magic=%I64d, folder=%s, poll=%dms).", _Symbol, InpMagicNumber, InpBridgeFolder, poll_ms);
   return INIT_SUCCEEDED;
  }

void OnDeinit(const int reason)
  {
   EventKillTimer();
   Comment("");
  }

void OnTick()
  {
   UpdateDailyRisk();
   CheckFridayFlatten();
   ManageVipSignalsAndPositions();
  }

void OnTimer()
  {
   UpdateDailyRisk();
   CheckFridayFlatten();
   bool cmd_acted = ProcessRemoteCommand();
   bool sig_acted = ProcessSignalInbox();
   ManageVipSignalsAndPositions();
   ulong now_ms = GetTickCount64();
   if(cmd_acted || sig_acted || (now_ms - g_last_state_ms) >= (ulong)MathMax(500, InpStateWriteIntervalMs))
     {
      WriteEaStateJson();
      UpdateHud();
      g_last_state_ms = now_ms;
     }
  }
//+------------------------------------------------------------------+
