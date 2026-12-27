// Instalador de un solo archivo para El escribano.
//
// El instalador final es este ejecutable + un ZIP del programa pegado al final
// + 8 bytes con el tamaño del ZIP. Al ejecutarse se extrae a la carpeta elegida
// (sin permisos de administrador), crea accesos directos y arranca el dictado.
//
// Se compila con el csc de .NET Framework que trae Windows:
//   csc /target:winexe ... installer_stub.cs
// (build_dist.py lo hace automáticamente).

using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;

namespace CohereTranscribeSetup
{
    internal sealed class PayloadStream : Stream
    {
        private readonly FileStream _base;
        private readonly long _start;
        private readonly long _length;
        private long _position;

        public PayloadStream(FileStream baseStream, long start, long length)
        {
            _base = baseStream;
            _start = start;
            _length = length;
            _position = 0;
        }

        public override bool CanRead { get { return true; } }
        public override bool CanSeek { get { return true; } }
        public override bool CanWrite { get { return false; } }
        public override long Length { get { return _length; } }
        public override long Position
        {
            get { return _position; }
            set
            {
                if (value < 0 || value > _length)
                    throw new IOException("Posicion fuera del rango del instalador.");
                _position = value;
            }
        }

        public override void Flush() { }

        public override int Read(byte[] buffer, int offset, int count)
        {
            long remaining = _length - _position;
            if (remaining <= 0) return 0;
            if ((long)count > remaining) count = (int)remaining;
            _base.Position = _start + _position;
            int read = _base.Read(buffer, offset, count);
            _position += read;
            return read;
        }

        public override long Seek(long offset, SeekOrigin origin)
        {
            long target;
            if (origin == SeekOrigin.Begin) target = offset;
            else if (origin == SeekOrigin.Current) target = _position + offset;
            else if (origin == SeekOrigin.End) target = _length + offset;
            else throw new ArgumentException("SeekOrigin no valido.");
            if (target < 0) throw new IOException("Seek antes del inicio del instalador.");
            if (target > _length) target = _length;
            _position = target;
            return _position;
        }

        public override void SetLength(long value) { throw new NotSupportedException(); }
        public override void Write(byte[] buffer, int offset, int count) { throw new NotSupportedException(); }
    }

    internal static class Installer
    {
        public const string AppName = "El escribano";

        public static string DefaultInstallDir()
        {
            return Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                "ElEscribano");
        }

        public static void ExtractTo(string installDir, Action<int, string> progress)
        {
            string exePath = Assembly.GetEntryAssembly().Location;
            string root = Path.GetFullPath(installDir);
            Directory.CreateDirectory(root);
            if (!root.EndsWith(Path.DirectorySeparatorChar.ToString()))
                root += Path.DirectorySeparatorChar;

            using (FileStream fs = new FileStream(exePath, FileMode.Open, FileAccess.Read, FileShare.Read))
            {
                long fileLength = fs.Length;
                if (fileLength < 12) throw new InvalidDataException("El instalador esta incompleto.");

                byte[] sizeBuf = new byte[8];
                fs.Position = fileLength - 8;
                ReadExactly(fs, sizeBuf, 8);
                long payloadSize = BitConverter.ToInt64(sizeBuf, 0);
                if (payloadSize <= 0 || payloadSize > fileLength - 8)
                    throw new InvalidDataException("El instalador no contiene los archivos del programa.");

                long payloadOffset = fileLength - 8 - payloadSize;
                fs.Position = payloadOffset;
                byte[] magic = new byte[4];
                ReadExactly(fs, magic, 4);
                if (magic[0] != (byte)'P' || magic[1] != (byte)'K' || magic[2] != 3 || magic[3] != 4)
                    throw new InvalidDataException("El contenido del instalador esta danado.");

                using (PayloadStream payload = new PayloadStream(fs, payloadOffset, payloadSize))
                using (ZipArchive zip = new ZipArchive(payload, ZipArchiveMode.Read))
                {
                    long total = 0;
                    foreach (ZipArchiveEntry entry in zip.Entries)
                    {
                        if (!entry.FullName.EndsWith("/")) total += entry.Length;
                    }
                    if (total <= 0) total = 1;

                    long copied = 0;
                    int lastPercent = -1;
                    byte[] buffer = new byte[1024 * 1024];
                    if (progress != null) progress(0, "Extrayendo archivos... 0%");

                    foreach (ZipArchiveEntry entry in zip.Entries)
                    {
                        string name = entry.FullName;
                        if (name.EndsWith("/")) continue;
                        string rel = name.Replace('/', Path.DirectorySeparatorChar);
                        string dest = Path.GetFullPath(Path.Combine(root, rel));
                        if (!dest.StartsWith(root, StringComparison.OrdinalIgnoreCase))
                            throw new InvalidDataException("Ruta no valida en el paquete: " + name);

                        string parent = Path.GetDirectoryName(dest);
                        if (!string.IsNullOrEmpty(parent)) Directory.CreateDirectory(parent);

                        using (Stream input = entry.Open())
                        using (FileStream output = new FileStream(dest, FileMode.Create, FileAccess.Write, FileShare.None, 1024 * 1024))
                        {
                            int n;
                            while ((n = input.Read(buffer, 0, buffer.Length)) > 0)
                            {
                                output.Write(buffer, 0, n);
                                copied += n;
                                int percent = (int)(copied * 100 / total);
                                if (percent > 100) percent = 100;
                                if (percent != lastPercent)
                                {
                                    lastPercent = percent;
                                    if (progress != null) progress(percent, "Extrayendo archivos... " + percent + "%");
                                }
                            }
                        }
                    }
                    if (progress != null) progress(100, "Extrayendo archivos... 100%");
                }
            }
        }

        private static void ReadExactly(Stream stream, byte[] buffer, int count)
        {
            int offset = 0;
            while (offset < count)
            {
                int n = stream.Read(buffer, offset, count - offset);
                if (n <= 0) throw new EndOfStreamException();
                offset += n;
            }
        }

        public static void CreateShortcut(string lnkPath, string installDir)
        {
            string exe = Path.Combine(installDir, "Dictar.exe");
            string parent = Path.GetDirectoryName(lnkPath);
            if (!string.IsNullOrEmpty(parent)) Directory.CreateDirectory(parent);

            Type shellType = Type.GetTypeFromProgID("WScript.Shell");
            if (shellType == null) throw new InvalidOperationException("WScript.Shell no esta disponible.");
            object shell = Activator.CreateInstance(shellType);
            try
            {
                object shortcut = shellType.InvokeMember(
                    "CreateShortcut", BindingFlags.InvokeMethod, null, shell, new object[] { lnkPath });
                try
                {
                    Type scType = shortcut.GetType();
                    scType.InvokeMember("TargetPath", BindingFlags.SetProperty, null, shortcut, new object[] { exe });
                    scType.InvokeMember("WorkingDirectory", BindingFlags.SetProperty, null, shortcut, new object[] { installDir });
                    scType.InvokeMember("Description", BindingFlags.SetProperty, null, shortcut,
                        new object[] { "El escribano - dictado en tiempo real" });
                    string icon = exe + ",0";
                    scType.InvokeMember("IconLocation", BindingFlags.SetProperty, null, shortcut, new object[] { icon });
                    scType.InvokeMember("Save", BindingFlags.InvokeMethod, null, shortcut, null);
                }
                finally
                {
                    if (shortcut != null) Marshal.FinalReleaseComObject(shortcut);
                }
            }
            finally
            {
                if (shell != null) Marshal.FinalReleaseComObject(shell);
            }
        }

        public static void CreateDesktopAndStartShortcuts(string installDir)
        {
            string desktop = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory),
                AppName + ".lnk");
            CreateShortcut(desktop, installDir);
            string programs = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.Programs),
                AppName + ".lnk");
            CreateShortcut(programs, installDir);
        }

        public static void StartApp(string installDir)
        {
            string exe = Path.Combine(installDir, "Dictar.exe");
            ProcessStartInfo psi = new ProcessStartInfo();
            psi.FileName = exe;
            psi.WorkingDirectory = installDir;
            psi.UseShellExecute = true;
            Process.Start(psi);
        }
    }

    internal sealed class InstallerForm : Form
    {
        private readonly TextBox pathBox;
        private readonly Button browseButton;
        private readonly CheckBox desktopBox;
        private readonly CheckBox runBox;
        private readonly Button installButton;
        private readonly ProgressBar progressBar;
        private readonly Label statusLabel;
        private bool installing;
        private bool done;

        public InstallerForm()
        {
            Text = "Instalar " + Installer.AppName;
            Font = new Font("Segoe UI", 9F);
            ClientSize = new Size(560, 300);
            FormBorderStyle = FormBorderStyle.FixedDialog;
            MaximizeBox = false;
            MinimizeBox = false;
            StartPosition = FormStartPosition.CenterScreen;

            Label title = new Label();
            title.Text = Installer.AppName;
            title.Font = new Font("Segoe UI", 15F, FontStyle.Bold);
            title.AutoSize = true;
            title.Location = new Point(20, 16);
            Controls.Add(title);

            Label intro = new Label();
            intro.Text = "Dictado en tiempo real en tu equipo. No necesita Python ni conexion a Internet.\n"
                + "Se instalara en tu carpeta de usuario (no hace falta ser administrador).";
            intro.AutoSize = false;
            intro.Location = new Point(22, 52);
            intro.Size = new Size(515, 42);
            Controls.Add(intro);

            Label dirLabel = new Label();
            dirLabel.Text = "Carpeta de instalacion:";
            dirLabel.AutoSize = true;
            dirLabel.Location = new Point(22, 104);
            Controls.Add(dirLabel);

            pathBox = new TextBox();
            pathBox.Text = Installer.DefaultInstallDir();
            pathBox.Location = new Point(22, 126);
            pathBox.Size = new Size(420, 24);
            Controls.Add(pathBox);

            browseButton = new Button();
            browseButton.Text = "Examinar...";
            browseButton.Location = new Point(450, 124);
            browseButton.Size = new Size(88, 27);
            browseButton.Click += delegate { Browse(); };
            Controls.Add(browseButton);

            desktopBox = new CheckBox();
            desktopBox.Text = "Crear acceso directo en el escritorio";
            desktopBox.Checked = true;
            desktopBox.AutoSize = true;
            desktopBox.Location = new Point(22, 162);
            Controls.Add(desktopBox);

            runBox = new CheckBox();
            runBox.Text = "Ejecutar al terminar la instalacion";
            runBox.Checked = true;
            runBox.AutoSize = true;
            runBox.Location = new Point(22, 186);
            Controls.Add(runBox);

            progressBar = new ProgressBar();
            progressBar.Location = new Point(22, 216);
            progressBar.Size = new Size(516, 20);
            progressBar.Minimum = 0;
            progressBar.Maximum = 100;
            Controls.Add(progressBar);

            statusLabel = new Label();
            statusLabel.Text = "Listo para instalar. Ocupa aproximadamente 1,8 GB.";
            statusLabel.AutoSize = false;
            statusLabel.Location = new Point(22, 240);
            statusLabel.Size = new Size(420, 20);
            Controls.Add(statusLabel);

            installButton = new Button();
            installButton.Text = "Instalar";
            installButton.Location = new Point(446, 256);
            installButton.Size = new Size(92, 30);
            installButton.Click += delegate { OnInstallClick(); };
            Controls.Add(installButton);

            FormClosing += delegate(object sender, FormClosingEventArgs e)
            {
                if (installing) e.Cancel = true;
            };
        }

        private void Browse()
        {
            using (FolderBrowserDialog dialog = new FolderBrowserDialog())
            {
                dialog.Description = "Elige la carpeta donde instalar El escribano";
                dialog.ShowNewFolderButton = true;
                try
                {
                    string current = pathBox.Text.Trim();
                    if (current.Length > 0)
                    {
                        string parent = Path.GetDirectoryName(current);
                        if (!string.IsNullOrEmpty(parent) && Directory.Exists(parent))
                            dialog.SelectedPath = parent;
                    }
                }
                catch (Exception) { }
                if (dialog.ShowDialog(this) == DialogResult.OK)
                {
                    pathBox.Text = Path.Combine(dialog.SelectedPath, "ElEscribano");
                }
            }
        }

        private void OnInstallClick()
        {
            if (done)
            {
                Close();
                return;
            }
            string dir;
            try
            {
                dir = Path.GetFullPath(pathBox.Text.Trim());
            }
            catch (Exception)
            {
                MessageBox.Show(this, "La carpeta de instalacion no es valida.", Installer.AppName,
                    MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return;
            }
            if (dir.Length == 0 || dir == Path.GetPathRoot(dir))
            {
                MessageBox.Show(this, "Elige una carpeta de instalacion valida.", Installer.AppName,
                    MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return;
            }
            if (Directory.Exists(dir) && Directory.GetFileSystemEntries(dir).Length > 0)
            {
                DialogResult answer = MessageBox.Show(this,
                    "La carpeta ya existe y no esta vacia:\n" + dir
                    + "\n\nSe sobrescribiran los archivos de El escribano. Continuar?",
                    Installer.AppName, MessageBoxButtons.YesNo, MessageBoxIcon.Question);
                if (answer != DialogResult.Yes) return;
            }

            installing = true;
            pathBox.Enabled = false;
            browseButton.Enabled = false;
            desktopBox.Enabled = false;
            runBox.Enabled = false;
            installButton.Enabled = false;
            progressBar.Value = 0;
            statusLabel.Text = "Preparando la instalacion...";

            Thread worker = new Thread(delegate() { RunInstall(dir); });
            worker.IsBackground = true;
            worker.Start();
        }

        private void RunInstall(string dir)
        {
            try
            {
                Installer.ExtractTo(dir, delegate(int percent, string message)
                {
                    if (IsDisposed) return;
                    BeginInvoke((MethodInvoker)delegate
                    {
                        int value = percent;
                        if (value < 0) value = 0;
                        if (value > 100) value = 100;
                        progressBar.Value = value;
                        statusLabel.Text = message;
                    });
                });
                if (IsDisposed) return;
                BeginInvoke((MethodInvoker)delegate { FinishInstall(dir); });
            }
            catch (Exception ex)
            {
                if (IsDisposed) return;
                BeginInvoke((MethodInvoker)delegate { FailInstall(ex); });
            }
        }

        private void FinishInstall(string dir)
        {
            installing = false;
            string warning = "";
            try
            {
                if (desktopBox.Checked)
                {
                    Installer.CreateShortcut(Path.Combine(
                        Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory),
                        Installer.AppName + ".lnk"), dir);
                }
                Installer.CreateShortcut(Path.Combine(
                    Environment.GetFolderPath(Environment.SpecialFolder.Programs),
                    Installer.AppName + ".lnk"), dir);
            }
            catch (Exception ex)
            {
                warning = ex.Message;
            }

            done = true;
            progressBar.Value = 100;
            statusLabel.Text = "Instalacion completada.";
            installButton.Text = "Cerrar";
            installButton.Enabled = true;

            if (warning.Length > 0)
            {
                MessageBox.Show(this,
                    "El programa se instalo, pero no se pudieron crear los accesos directos:\n" + warning,
                    Installer.AppName, MessageBoxButtons.OK, MessageBoxIcon.Warning);
            }

            if (runBox.Checked)
            {
                try
                {
                    Installer.StartApp(dir);
                    Close();
                }
                catch (Exception ex)
                {
                    MessageBox.Show(this, "No se pudo iniciar el programa:\n" + ex.Message,
                        Installer.AppName, MessageBoxButtons.OK, MessageBoxIcon.Error);
                }
            }
        }

        private void FailInstall(Exception ex)
        {
            installing = false;
            pathBox.Enabled = true;
            browseButton.Enabled = true;
            desktopBox.Enabled = true;
            runBox.Enabled = true;
            installButton.Enabled = true;
            statusLabel.Text = "Error durante la instalacion.";
            MessageBox.Show(this, "No se pudo instalar:\n" + ex.Message,
                Installer.AppName, MessageBoxButtons.OK, MessageBoxIcon.Error);
        }
    }

    internal static class Program
    {
        [STAThread]
        private static int Main(string[] args)
        {
            bool silent = false;
            bool noShortcuts = false;
            bool noRun = false;
            int waitPid = 0;
            string installDir = null;
            string shortcutDir = null;

            for (int i = 0; i < args.Length; i++)
            {
                string a = args[i];
                if (a == "--silent") silent = true;
                else if (a == "--no-shortcuts") noShortcuts = true;
                else if (a == "--no-run") noRun = true;
                else if (a == "--dir" && i + 1 < args.Length) installDir = args[++i];
                else if (a == "--shortcut-dir" && i + 1 < args.Length) shortcutDir = args[++i];
                else if (a == "--wait-pid" && i + 1 < args.Length)
                {
                    int parsed;
                    if (int.TryParse(args[++i], out parsed) && parsed > 0) waitPid = parsed;
                }
            }

            if (installDir == null) installDir = Installer.DefaultInstallDir();

            if (silent)
            {
                try
                {
                    if (waitPid > 0) WaitForProcessExit(waitPid, 30000);
                    Installer.ExtractTo(installDir, null);
                    if (!noShortcuts)
                    {
                        Directory.CreateDirectory(shortcutDir != null ? shortcutDir :
                            Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory));
                        if (shortcutDir != null)
                        {
                            Installer.CreateShortcut(
                                Path.Combine(shortcutDir, Installer.AppName + ".lnk"), installDir);
                        }
                        else
                        {
                            Installer.CreateDesktopAndStartShortcuts(installDir);
                        }
                    }
                    if (!noRun) Installer.StartApp(installDir);
                    return 0;
                }
                catch (Exception ex)
                {
                    try
                    {
                        string log = Path.Combine(Path.GetTempPath(), "ElEscribano-setup-error.log");
                        File.WriteAllText(log, ex.ToString(), Encoding.UTF8);
                    }
                    catch (Exception) { }
                    return 1;
                }
            }

            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.Run(new InstallerForm());
            return 0;
        }

        // En una actualizacion desde la app: espera a que el widget se cierre
        // para poder sobrescribir los archivos que tiene abiertos.
        private static void WaitForProcessExit(int pid, int timeoutMs)
        {
            try
            {
                using (Process process = Process.GetProcessById(pid))
                {
                    if (!process.WaitForExit(timeoutMs))
                    {
                        try
                        {
                            process.Kill();
                            process.WaitForExit(3000);
                        }
                        catch (Exception) { }
                    }
                }
            }
            catch (ArgumentException) { }
            catch (Exception) { }
            // Un margen para que Windows termine de soltar los archivos abiertos.
            Thread.Sleep(500);
        }
    }
}
