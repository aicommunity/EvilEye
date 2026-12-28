using System;
using System.IO;
using System.Reflection;
using System.Text;

namespace EvilEye.Setup
{
    // Framework 4.7+ reads high-DPI switches from the AppDomain configuration.
    // Keep a single distributed EXE: configure a fresh domain before WinForms starts.
    internal static class DpiBootstrap
    {
        const string DomainName = "EvilEye.HighDpi";
        public static int? Run(string[] args)
        {
            if (AppDomain.CurrentDomain.FriendlyName == DomainName) return null;
            string directory = Path.Combine(Path.GetTempPath(), "evileye-dpi-" + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(directory);
            string configuration = Path.Combine(directory, "application.config");
            File.WriteAllText(configuration,
                "<configuration><startup><supportedRuntime version=\"v4.0\" sku=\".NETFramework,Version=v4.7.2\" /></startup>"
                + "<System.Windows.Forms.ApplicationConfigurationSection>"
                + "<add key=\"DpiAwareness\" value=\"PerMonitorV2\" />"
                + "</System.Windows.Forms.ApplicationConfigurationSection></configuration>", Encoding.UTF8);
            AppDomain domain = null;
            try
            {
                string executable = Assembly.GetExecutingAssembly().Location;
                domain = AppDomain.CreateDomain(DomainName, null, new AppDomainSetup {
                    ApplicationBase = Path.GetDirectoryName(executable), ConfigurationFile = configuration });
                return domain.ExecuteAssembly(executable, args);
            }
            finally
            {
                if (domain != null) AppDomain.Unload(domain);
                try { File.Delete(configuration); Directory.Delete(directory); } catch (IOException) { }
                catch (UnauthorizedAccessException) { }
            }
        }
    }
}
