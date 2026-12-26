//+------------------------------------------------------------------+
//|  CalendarExport.mq5                                              |
//|  把 MT5 内置经济日历导出到 Common\Files\economic_calendar.tsv    |
//|  时间 = 交易服务器时间 (TimeTradeServer) —— 与图表 tick 同一基准  |
//+------------------------------------------------------------------+
#property copyright "MT5_Price-Tracking"
#property version   "1.00"
#property script_show_inputs

input int InpDaysBack    = 365;  // 导出前几天（2026 全年波动统计用；可改更大）
input int InpDaysForward = 14;   // 导出后几天

//+------------------------------------------------------------------+
string ValStr(const long v)
{
   if(v == LONG_MIN)
      return("");
   return(IntegerToString(v));
}

//+------------------------------------------------------------------+
void OnStart()
{
   datetime to   = TimeCurrent() + InpDaysForward * 86400;
   datetime from = TimeCurrent() - InpDaysBack * 86400;

   MqlCalendarValue values[];
   ResetLastError();
   int n = CalendarValueHistory(values, from, to);
   if(n <= 0)
   {
      PrintFormat("CalendarValueHistory 返回 %d 条 (err=%d)。请确认终端「工具箱-日历」有数据。",
                  n, GetLastError());
      return;
   }

   MqlCalendarCountry countries[];
   int nc = CalendarCountries(countries);

   int fh = FileOpen("economic_calendar.tsv", FILE_WRITE|FILE_TXT|FILE_UNICODE|FILE_COMMON);
   if(fh == INVALID_HANDLE)
   {
      PrintFormat("FileOpen 失败 err=%d", GetLastError());
      return;
   }

   FileWriteString(fh,
      "time\tepoch_ms\tcurrency\tcountry\timportance\tevent\tactual\tforecast\tprevious\tevent_id\tsource_url\tevent_code\tunit\tmultiplier\tdigits\tcurrency_symbol\r\n");

   int written = 0;
   for(int i = 0; i < n; i++)
   {
      MqlCalendarEvent ev;
      if(!CalendarEventById(values[i].event_id, ev))
         continue;

      string ccy  = "";
      string ccode = "";
      string csym = "";
      for(int k = 0; k < nc; k++)
      {
         if(countries[k].id == ev.country_id)
         {
            ccy   = countries[k].currency;
            ccode = countries[k].code;
            csym  = countries[k].currency_symbol;
            break;
         }
      }

      datetime t  = values[i].time;                 // 服务器时间
      long     ms = (long)t * 1000;                 // 服务器时间当 UTC 读的 epoch 毫秒

      string evname = ev.name;
      StringReplace(evname, "\t", " ");
      StringReplace(evname, "\r", " ");
      StringReplace(evname, "\n", " ");

      string src = ev.source_url;
      StringReplace(src, "\t", " ");
      StringReplace(src, "\r", " ");
      StringReplace(src, "\n", " ");
      string code = ev.event_code;
      StringReplace(code, "\t", " ");

      FileWriteString(fh,
         TimeToString(t, TIME_DATE|TIME_MINUTES) + "\t" +
         IntegerToString(ms) + "\t" +
         ccy + "\t" +
         ccode + "\t" +
         IntegerToString((int)ev.importance) + "\t" +
         evname + "\t" +
         ValStr(values[i].actual_value) + "\t" +
         ValStr(values[i].forecast_value) + "\t" +
         ValStr(values[i].prev_value) + "\t" +
         IntegerToString((long)values[i].event_id) + "\t" +
         src + "\t" +
         code + "\t" +
         EnumToString(ev.unit) + "\t" +
         EnumToString(ev.multiplier) + "\t" +
         IntegerToString((int)ev.digits) + "\t" +
         csym + "\r\n");
      written++;
   }

   FileClose(fh);
   PrintFormat("已导出 %d 条经济日历事件 → Common\\Files\\economic_calendar.tsv (%s ~ %s 服务器时间)",
               written, TimeToString(from, TIME_DATE|TIME_MINUTES), TimeToString(to, TIME_DATE|TIME_MINUTES));
}
//+------------------------------------------------------------------+
