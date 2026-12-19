<#
.SYNOPSIS
  Poe a chave da Coinbase (CDP, so leitura) no .env do notebook e reinicia o crypto (CRYP-118).

.DESCRIPTION
  Le o arquivo JSON que o portal da Coinbase (https://portal.cdp.coinbase.com) baixa ao criar a
  chave (cdp_api_key.json, com "name" e "privateKey"), confere que e uma chave ECDSA da Advanced
  Trade, e grava no .env:

    COINBASE__API_KEY=organizations/.../apiKeys/...
    COINBASE__API_SECRET="-----BEGIN EC PRIVATE KEY-----\n...\n-----END EC PRIVATE KEY-----\n"

  O segredo vai numa linha so, entre aspas duplas, com \n no lugar das quebras (o sistema
  aceita as duas formas). Nada do segredo aparece na tela. Antes de mexer, o .env vai para
  uma copia ao lado (.env.antes-coinbase-AAAAMMDD-HHMMSS); se ja havia chave da Coinbase,
  as linhas antigas saem.

  Depois recria o conteiner crypto (o env_file so e lido na criacao) e mostra o que a tela
  Status diz da Coinbase.

.PARAMETER Arquivo
  O JSON baixado do portal. Padrao: cdp_api_key.json na pasta Downloads.

.PARAMETER ArquivoEnv
  O .env do notebook. Padrao: C:\MyWorkspace\claude-code\crypto\.env.

.PARAMETER SemReiniciar
  So grava o .env, sem recriar o conteiner.

.PARAMETER ApagarArquivo
  Apaga o JSON baixado depois de gravar (recomendado: a chave fica so no .env).

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File implantacao\notebook\coinbase-chave.ps1 -ApagarArquivo
#>
[CmdletBinding()]
param(
    [string]$Arquivo = (Join-Path $HOME 'Downloads\cdp_api_key.json'),
    [string]$ArquivoEnv = 'C:\MyWorkspace\claude-code\crypto\.env',
    [switch]$SemReiniciar,
    [switch]$ApagarArquivo
)

$ErrorActionPreference = 'Stop'

function Write-Passo([string]$texto) { Write-Host "-> $texto" -ForegroundColor Cyan }

if (-not (Test-Path $Arquivo)) {
    throw "Nao achei o arquivo da chave em '$Arquivo'. Passe o caminho com -Arquivo."
}
if (-not (Test-Path $ArquivoEnv)) {
    throw "Nao achei o .env em '$ArquivoEnv'. Passe o caminho com -ArquivoEnv."
}

Write-Passo "Lendo a chave de $Arquivo"
$json = Get-Content -Raw -Encoding UTF8 $Arquivo | ConvertFrom-Json
$nome = $json.name
if (-not $nome) { $nome = $json.id }
$privada = $json.privateKey

if (-not $nome -or -not $privada) {
    throw 'O arquivo nao tem "name" e "privateKey". Baixe de novo o JSON da chave no portal CDP.'
}
if ($nome -notlike 'organizations/*/apiKeys/*') {
    throw ("O nome da chave nao tem o formato organizations/.../apiKeys/... . Provavelmente e uma " +
        "chave Ed25519: crie outra escolhendo o algoritmo ECDSA (a Advanced Trade pelo ccxt usa ECDSA).")
}
if ($privada -notmatch 'BEGIN EC PRIVATE KEY') {
    throw 'A chave privada nao e PEM ECDSA (BEGIN EC PRIVATE KEY). Crie a chave com o algoritmo ECDSA.'
}

# Quebras de linha reais -> \n literal, numa linha so entre aspas duplas.
$segredo = ($privada -replace "`r`n", "`n") -replace "`n", '\n'
$linhaChave = "COINBASE__API_KEY=$nome"
$linhaSegredo = "COINBASE__API_SECRET=`"$segredo`""

$carimbo = Get-Date -Format 'yyyyMMdd-HHmmss'
$copia = "$ArquivoEnv.antes-coinbase-$carimbo"
Copy-Item $ArquivoEnv $copia
Write-Passo "Copia do .env de antes: $copia"

$linhas = [System.IO.File]::ReadAllLines($ArquivoEnv)
$mantidas = $linhas | Where-Object { $_ -notmatch '^\s*COINBASE__API_(KEY|SECRET)\s*=' }
$removidas = $linhas.Count - @($mantidas).Count
$novas = @($mantidas) + @(
    '',
    '# Coinbase Advanced Trade, chave so leitura (CRYP-118), gravada por coinbase-chave.ps1',
    $linhaChave,
    $linhaSegredo
)
$utf8SemBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllLines($ArquivoEnv, [string[]]$novas, $utf8SemBom)

$final = $nome.Substring([Math]::Max(0, $nome.Length - 6))
Write-Passo "Gravado no .env: COINBASE__API_KEY (termina em ...$final) e COINBASE__API_SECRET (oculto)"
if ($removidas -gt 0) { Write-Passo "Linhas antigas da Coinbase removidas: $removidas" }

if ($ApagarArquivo) {
    Remove-Item $Arquivo
    Write-Passo "Arquivo baixado apagado: $Arquivo"
} else {
    Write-Host "   Lembrete: apague $Arquivo quando terminar (a chave deve morar so no .env)." -ForegroundColor Yellow
}

if ($SemReiniciar) {
    Write-Passo 'Feito (sem reiniciar). Para valer: docker compose up -d --force-recreate crypto'
    return
}

$pasta = Split-Path -Parent $ArquivoEnv
Write-Passo 'Recriando o conteiner crypto (o .env so e lido na criacao)'
Push-Location $pasta
try {
    docker compose up -d --force-recreate crypto
    if ($LASTEXITCODE -ne 0) { throw 'docker compose falhou; veja a saida acima.' }
} finally {
    Pop-Location
}

Write-Passo 'Esperando a API responder e a Coinbase aparecer na tela Status (ate 3 min)'
$url = 'http://127.0.0.1:8000/crypto-traders/api/status'
$limite = (Get-Date).AddMinutes(3)
$coinbase = $null
while ((Get-Date) -lt $limite) {
    Start-Sleep -Seconds 10
    try {
        $status = Invoke-RestMethod -Uri $url -TimeoutSec 10
        $coinbase = $status.dependencias | Where-Object { $_.nome -eq 'coinbase' }
        if ($coinbase -and $coinbase.estado -ne 'nao_configurado' -and $coinbase.detalhe -match 'taxa') { break }
    } catch {
        # A API ainda esta subindo.
    }
}

if (-not $coinbase) {
    Write-Host "A API nao respondeu em 3 min. Veja: docker logs --tail 50 crypto" -ForegroundColor Red
    exit 1
}
$cor = if ($coinbase.estado -eq 'operacional') { 'Green' } else { 'Yellow' }
Write-Host ''
Write-Host "Coinbase na tela Status: $($coinbase.estado)" -ForegroundColor $cor
Write-Host "  $($coinbase.detalhe)"
if ($coinbase.detalhe -match 'reserva') {
    Write-Host ('  A taxa ainda e a de reserva: a leitura da taxa da conta falhou. Confira se a chave tem a ' +
        'permissao View e veja: docker logs crypto 2>&1 | Select-String mesa.taxa') -ForegroundColor Yellow
}
