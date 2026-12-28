param(
    [Parameter(Mandatory = $true)][string]$SetupPath,
    [string]$ReportPath
)

$ErrorActionPreference = 'Stop'
if (-not (Test-Path -LiteralPath $SetupPath -PathType Leaf)) { throw "Setup EXE not found: $SetupPath" }
$SetupPath = (Resolve-Path -LiteralPath $SetupPath).Path

$assembly = [System.Reflection.Assembly]::LoadFrom($SetupPath)
$probeType = $assembly.GetType('EvilEye.Setup.GpuProbe', $true)
$flags = [System.Reflection.BindingFlags]::Static -bor [System.Reflection.BindingFlags]::NonPublic
$eligibility = $probeType.GetMethod('IsCudaSupported', $flags)
if (-not $eligibility) { throw 'CUDA eligibility policy entry point is missing.' }

function Assert-CudaEligibility([int]$NvidiaCount, [string]$DriverVersion, [bool]$DriverInitialized,
    [int]$DeviceCount, [object[]]$Capabilities, [bool]$Expected) {
    $items = New-Object 'System.Collections.Generic.List[System.Tuple[int,int]]'
    foreach ($capability in $Capabilities) {
        $parts = ([string]$capability).Split('.')
        $items.Add([System.Tuple]::Create([int]$parts[0], [int]$parts[1]))
    }
    $arguments = New-Object 'object[]' 5
    $arguments[0] = $NvidiaCount
    $arguments[1] = $DriverVersion
    $arguments[2] = $DriverInitialized
    $arguments[3] = $DeviceCount
    $arguments[4] = [System.Collections.Generic.IEnumerable[System.Tuple[int,int]]]$items
    $actual = [bool]$eligibility.Invoke($null, $arguments)
    if ($actual -ne $Expected) {
        throw "CUDA policy mismatch: NVIDIA=$NvidiaCount driver=$DriverVersion initialized=$DriverInitialized devices=$DeviceCount expected=$Expected actual=$actual"
    }
}

Assert-CudaEligibility 1 '570.65' $true 1 @('7.5') $true
Assert-CudaEligibility 2 '572.10' $true 2 @('6.1', '8.0') $true
Assert-CudaEligibility 1 '570.64' $true 1 @('8.0') $false
Assert-CudaEligibility 1 '570.65' $true 1 @('7.4') $false
Assert-CudaEligibility 1 '570.65' $false 1 @('8.0') $false
Assert-CudaEligibility 1 '570.65' $true 0 @('8.0') $false
Assert-CudaEligibility 0 '570.65' $true 1 @('8.0') $false

$probeStart = New-Object System.Diagnostics.ProcessStartInfo
$probeStart.FileName = $SetupPath
$probeStart.Arguments = '/internal-gpu-probe'
$probeStart.UseShellExecute = $false
$probeStart.CreateNoWindow = $true
$probeStart.RedirectStandardOutput = $true
$probeStart.RedirectStandardError = $true
$probeStart.StandardOutputEncoding = [System.Text.Encoding]::UTF8
$probeStart.StandardErrorEncoding = [System.Text.Encoding]::UTF8
$probeProcess = New-Object System.Diagnostics.Process
$probeProcess.StartInfo = $probeStart
if (-not $probeProcess.Start()) { throw 'Could not start the isolated GPU probe.' }
$stdoutTask = $probeProcess.StandardOutput.ReadToEndAsync()
$stderrTask = $probeProcess.StandardError.ReadToEndAsync()
if (-not $probeProcess.WaitForExit(10000)) {
    try { $probeProcess.Kill() } catch { }
    throw 'Isolated GPU probe exceeded its 10-second timeout.'
}
$probeProcess.WaitForExit()
$probeExit = $probeProcess.ExitCode
if ($probeExit -ne 0) { throw "Isolated GPU probe exited with code $probeExit. $($stderrTask.Result)" }
$probeText = $stdoutTask.Result.Trim()
try { $probe = $probeText | ConvertFrom-Json }
catch { throw "GPU probe returned invalid JSON: $($_.Exception.Message)" }
if ($probe.recommended_profile -notin @('cpu', 'cuda') -or $null -eq $probe.cuda_supported -or
    $null -eq $probe.cuda_driver_initialized -or $null -eq $probe.cuda_device_count) {
    throw 'GPU probe JSON is missing its CUDA readiness fields.'
}
if ($probe.cuda_supported -and $probe.recommended_profile -ne 'cuda') {
    throw 'GPU probe reported CUDA support but did not recommend the CUDA profile.'
}
if (-not $probe.cuda_supported -and $probe.recommended_profile -ne 'cpu') {
    throw 'GPU probe recommended CUDA without passing readiness checks.'
}

$report = [ordered]@{
    schema_version = 1
    ok = $true
    cuda_policy_fixture_count = 7
    hardware_probe = $probe
}
if (-not [string]::IsNullOrWhiteSpace($ReportPath)) {
    $reportPathFull = [System.IO.Path]::GetFullPath($ReportPath)
    [System.IO.Directory]::CreateDirectory([System.IO.Path]::GetDirectoryName($reportPathFull)) | Out-Null
    [System.IO.File]::WriteAllText($reportPathFull,
        ($report | ConvertTo-Json -Depth 10), [System.Text.UTF8Encoding]::new($false))
}

Write-Output 'PASS: CUDA profile fixtures and isolated GPU probe.'
Write-Output ("Hardware probe: profile={0}; initialized={1}; devices={2}" -f `
    $probe.recommended_profile, $probe.cuda_driver_initialized, $probe.cuda_device_count)
