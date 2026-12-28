using System;
using System.IO;
using System.Threading;
namespace EvilEye.Setup {
    // Execute from a disposable folder. Seed a truncated .part as after a dropped connection.
    static class TestFetch {
        static int Main(string[] names) {
            var p=new Payload();
            foreach(var name in names) {
                var a=p.Get(name);
                using(var f=File.OpenRead(Path.Combine("..",name)))
                using(var part=File.Create(name+".part")) {
                    var prefix=new byte[512];
                    part.Write(prefix,0,f.Read(prefix,0,prefix.Length));
                }
                Downloader.Fetch(a.Sources,a.Sha256,a.Size,name,Console.WriteLine,null,CancellationToken.None);
                if(Downloader.Sha256(name)!=a.Sha256) return 1;
                Console.WriteLine("OK "+name);
            }
            return 0;
        }
    }
}
