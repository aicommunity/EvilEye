using System;
using System.Collections.Generic;
using System.IO;
using System.Text;
using System.Web.Script.Serialization;

namespace EvilEye.Setup
{
    internal static class Json
    {
        public static string Str(IDictionary<string, object> d, string key, string def = "")
        {
            object v;
            return d != null && d.TryGetValue(key, out v) && v != null ? Convert.ToString(v) : def;
        }
        public static bool Bool(IDictionary<string, object> d, string key)
        {
            object v;
            return d != null && d.TryGetValue(key, out v) && v is bool && (bool)v;
        }
        public static long Long(IDictionary<string, object> d, string key)
        {
            object v;
            return d != null && d.TryGetValue(key, out v) && v != null ? Convert.ToInt64(v) : 0;
        }
        public static IDictionary<string, object> Obj(IDictionary<string, object> d, string key)
        {
            object v;
            return d != null && d.TryGetValue(key, out v) ? v as IDictionary<string, object> : null;
        }
        public static List<IDictionary<string, object>> List(IDictionary<string, object> d, string key)
        {
            var result = new List<IDictionary<string, object>>(); object v;
            if (d != null && d.TryGetValue(key, out v) && v is System.Collections.ArrayList)
                foreach (var item in (System.Collections.ArrayList)v)
                    if (item is IDictionary<string, object>) result.Add((IDictionary<string, object>)item);
            return result;
        }
        public static List<string> Strings(IDictionary<string, object> d, string key)
        {
            var result = new List<string>(); object v;
            if (d != null && d.TryGetValue(key, out v) && v is System.Collections.ArrayList)
                foreach (var item in (System.Collections.ArrayList)v) result.Add(Convert.ToString(item));
            return result;
        }
        public static IDictionary<string, object> Parse(string text)
        {
            return new JavaScriptSerializer { MaxJsonLength = int.MaxValue }
                .Deserialize<Dictionary<string, object>>(text);
        }
        public static string Pretty(string json)
        {
            var sb = new StringBuilder(); int indent = 0; bool inString = false;
            for (int i = 0; i < json.Length; i++)
            {
                char c = json[i];
                if (c == '"' && (i == 0 || json[i - 1] != '\\')) inString = !inString;
                if (inString) { sb.Append(c); continue; }
                switch (c)
                {
                    case '{': case '[': sb.Append(c).Append('\n').Append(' ', ++indent * 2); break;
                    case '}': case ']': sb.Append('\n').Append(' ', --indent * 2).Append(c); break;
                    case ',': sb.Append(c).Append('\n').Append(' ', indent * 2); break;
                    case ':': sb.Append(": "); break;
                    default: sb.Append(c); break;
                }
            }
            return sb + "\n";
        }
    }
}
