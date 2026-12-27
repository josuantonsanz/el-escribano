// Lanzador sin ventana de consola para El escribano.
//
// Se compila como Dictar.exe (subsistema grafico) y arranca el Python embebido
// con pythonw.exe + dictado_qt.py. Al usar pythonw.exe no se abre ninguna
// terminal: solo aparece el widget flotante.

using System;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Windows.Forms;

namespace CohereTranscribeLauncher
{
    internal static class Program
    {
        [STAThread]
        private static int Main(string[] args)
        {
            string dir = AppDomain.CurrentDomain.BaseDirectory;
            string pythonw = Path.Combine(Path.Combine(dir, "runtime"), "pythonw.exe");
            string script = Path.Combine(dir, "dictado_qt.py");

            if (!File.Exists(pythonw) || !File.Exists(script))
            {
                MessageBox.Show(
                    "No se encuentran los archivos de El escribano en:\n" + dir +
                    "\n\nVuelve a ejecutar el instalador.",
                    "El escribano",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error);
                return 1;
            }

            StringBuilder arguments = new StringBuilder();
            arguments.Append(Quote(script));
            for (int i = 0; i < args.Length; i++)
            {
                arguments.Append(' ');
                arguments.Append(Quote(args[i]));
            }

            ProcessStartInfo psi = new ProcessStartInfo();
            psi.FileName = pythonw;
            psi.Arguments = arguments.ToString();
            psi.WorkingDirectory = dir;
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            try
            {
                Process.Start(psi);
                return 0;
            }
            catch (Exception ex)
            {
                MessageBox.Show(
                    "No se pudo iniciar El escribano:\n" + ex.Message,
                    "El escribano",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error);
                return 1;
            }
        }

        private static string Quote(string value)
        {
            if (value.Length == 0) return "\"\"";
            if (value.IndexOfAny(new char[] { ' ', '\t', '"', '\n', '\r' }) < 0) return value;
            StringBuilder sb = new StringBuilder();
            sb.Append('"');
            int backslashes = 0;
            for (int i = 0; i < value.Length; i++)
            {
                char c = value[i];
                if (c == '\\')
                {
                    backslashes++;
                }
                else if (c == '"')
                {
                    sb.Append('\\', backslashes * 2 + 1);
                    sb.Append('"');
                    backslashes = 0;
                }
                else
                {
                    if (backslashes > 0)
                    {
                        sb.Append('\\', backslashes);
                        backslashes = 0;
                    }
                    sb.Append(c);
                }
            }
            if (backslashes > 0) sb.Append('\\', backslashes * 2);
            sb.Append('"');
            return sb.ToString();
        }
    }
}
