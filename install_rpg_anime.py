#!/usr/bin/env python3
"""
Instalador do RPG Anime Modpack para TLauncher.
Roda no Linux e no Windows. Baixa o pacote da VPS e configura o perfil
Forge 1.20.1 automaticamente dentro da pasta .minecraft do TLauncher.

Migra automaticamente quem ja tinha o Danny's AoT (Fabric) instalado: os
dois modpacks usam mod loaders diferentes (Fabric x Forge) e NAO podem
coexistir na mesma pasta mods/ - misturar os dois faz o jogo nem abrir.
"""
import json
import os
import platform
import shutil
import ssl
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile

try:
    import certifi
    _SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())
except Exception:
    # sem certifi disponivel, usa o contexto padrao do sistema mesmo
    _SSL_CONTEXT = ssl.create_default_context()

MODPACK_URL = "https://minecraft.smartcal.com.br/rpg-anime-modpack.zip"
SERVER_NAME = "RPG Anime Modpack (beta)"
SERVER_IP = "minecraft.smartcal.com.br"
MC_VERSION = "1.20.1"
FORGE_VERSION = "47.4.10"
FORGE_INSTALLER_URL = (
    f"https://maven.minecraftforge.net/net/minecraftforge/forge/"
    f"{MC_VERSION}-{FORGE_VERSION}/forge-{MC_VERSION}-{FORGE_VERSION}-installer.jar"
)
PROFILE_ID = "rpg-anime"
PROFILE_NAME = "RPG Anime Modpack"
KNOWN_CONFLICTS = ["tl_skin_cape"]  # mods do proprio TLauncher que colidem com o pack

# Manifesto do pack antigo (Danny's AoT, Fabric) - usado so pra detectar e
# migrar uma instalacao anterior, nunca escrito por este instalador.
OLD_MANIFEST_NAME = ".dannysaot_manifest.json"
MANIFEST_NAME = ".rpganime_manifest.json"


def log(msg):
    print(f"[instalador] {msg}", flush=True)


def find_minecraft_dir() -> str:
    """Acha a pasta .minecraft do TLauncher no SO atual."""
    system = platform.system()
    if system == "Windows":
        appdata = os.environ.get("APPDATA")
        if not appdata:
            raise RuntimeError("Nao encontrei a variavel %APPDATA%.")
        candidate = os.path.join(appdata, ".minecraft")
    else:
        candidate = os.path.expanduser("~/.minecraft")

    if not os.path.isdir(candidate):
        raise RuntimeError(
            f"Pasta .minecraft nao encontrada em '{candidate}'. "
            "Abra o TLauncher pelo menos uma vez antes de rodar este instalador."
        )
    return candidate


def download(url: str, dest: str):
    log(f"Baixando {url} ...")
    req = urllib.request.Request(url, headers={"User-Agent": "rpg-anime-installer/1.0"})
    with urllib.request.urlopen(req, timeout=120, context=_SSL_CONTEXT) as resp, open(dest, "wb") as out:
        total = int(resp.headers.get("Content-Length", 0))
        downloaded = 0
        chunk = resp.read(1024 * 256)
        while chunk:
            out.write(chunk)
            downloaded += len(chunk)
            if total:
                pct = downloaded * 100 // total
                print(f"\r  {pct}% ({downloaded // 1024 // 1024}MB / {total // 1024 // 1024}MB)", end="", flush=True)
            chunk = resp.read(1024 * 256)
    print()
    log("Download concluido.")


# --- migracao do Danny's AoT (Fabric) - loader diferente, nao pode ficar junto ---

def migrate_old_pack_if_present(mc_dir: str):
    """Se existir uma instalacao anterior do Danny's AoT (Fabric) rastreada
    pelo manifesto dela, tira todos os arquivos que ELA instalou (mods,
    mods client-only, shaders que vieram do pack antigo) da pasta
    compartilhada, guardando tudo numa pasta de backup ao lado do
    .minecraft. Fabric e Forge nao podem coexistir na mesma mods/ - se nao
    limpar isso antes, o jogo nem abre com o pack novo.

    So roda a migracao uma vez: depois de mover os arquivos, renomeia o
    manifesto antigo pra .migrated, entao rodar o instalador de novo (ex:
    pra atualizar o pack novo) nao tenta migrar de novo nem apaga nada.
    """
    old_manifest_path = os.path.join(mc_dir, OLD_MANIFEST_NAME)
    if not os.path.isfile(old_manifest_path):
        return  # nunca teve o pack antigo instalado por aqui, nada a fazer

    log("Instalacao anterior do Danny's AoT (Fabric) detectada.")
    try:
        with open(old_manifest_path, "r", encoding="utf-8") as f:
            old_manifest = json.load(f)
    except Exception as e:
        log(f"AVISO: nao consegui ler o manifesto antigo ({e}), pulando migracao automatica.")
        return

    tracked_mod_files = set(old_manifest.get("mods", [])) | set(old_manifest.get("client_mods", []))
    if not tracked_mod_files:
        log("Manifesto antigo nao lista nenhum mod, nada pra migrar.")
        os.rename(old_manifest_path, old_manifest_path + ".migrated")
        return

    backup_dir = os.path.join(
        os.path.dirname(mc_dir), "dannys-aot-mods-backup-" + time.strftime("%Y%m%d_%H%M%S")
    )
    mods_dir = os.path.join(mc_dir, "mods")
    os.makedirs(backup_dir, exist_ok=True)

    moved = 0
    for fname in tracked_mod_files:
        src = os.path.join(mods_dir, fname)
        if os.path.isfile(src):
            shutil.move(src, os.path.join(backup_dir, fname))
            moved += 1

    log(f"{moved} mod(s) do Danny's AoT (Fabric) movidos pra: {backup_dir}")
    log("(Pra jogar o Danny's AoT de novo no futuro, essa pasta tem tudo que foi tirado.)")

    # marca como migrado - nao roda essa logica de novo em proximas execucoes
    os.rename(old_manifest_path, old_manifest_path + ".migrated")


def _load_manifest(mc_dir: str) -> dict:
    path = os.path.join(mc_dir, MANIFEST_NAME)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {k: set(v) for k, v in data.items()}
    except Exception:
        return {}


def _save_manifest(mc_dir: str, manifest: dict):
    path = os.path.join(mc_dir, MANIFEST_NAME)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({k: sorted(v) for k, v in manifest.items()}, f, indent=2)


def _sync_dir(src_dir: str, dst_dir: str, previous: set) -> set:
    """Copia tudo de src_dir pra dst_dir, removendo antes qualquer arquivo que
    a gente mesmo tenha instalado numa vez anterior e que nao existe mais no
    pacote novo (evita duplicata quando um arquivo muda de versao). Nunca
    mexe em arquivos que nao estao no manifesto anterior (coisas que o
    usuario adicionou por conta propria). os.makedirs(..., exist_ok=True)
    garante que rodar isso de novo numa pasta que ja existe nao da erro."""
    os.makedirs(dst_dir, exist_ok=True)
    if not os.path.isdir(src_dir):
        return set()

    # so trata arquivo de verdade como "mod" - pastas perdidas (cache de
    # algum mod, .connector etc) nao deveriam estar no pacote, mas se
    # aparecerem a gente ignora em vez de quebrar o instalador inteiro.
    new_files = set()
    for fname in os.listdir(src_dir):
        if os.path.isfile(os.path.join(src_dir, fname)):
            new_files.add(fname)
        else:
            log(f"AVISO: ignorando '{fname}' dentro do pacote (nao e um arquivo).")
    stale = previous - new_files
    for fname in stale:
        stale_path = os.path.join(dst_dir, fname)
        if os.path.isfile(stale_path):
            log(f"Removendo versao antiga: {fname}")
            os.remove(stale_path)

    for fname in new_files:
        shutil.copy2(os.path.join(src_dir, fname), os.path.join(dst_dir, fname))

    return new_files


def install_mods_and_config(mc_dir: str, modpack_zip: str):
    log("Extraindo mods, config e shaders...")
    with tempfile.TemporaryDirectory() as tmp:
        with zipfile.ZipFile(modpack_zip) as z:
            z.extractall(tmp)

        mods_dst = os.path.join(mc_dir, "mods")
        config_dst = os.path.join(mc_dir, "config")
        shaderpacks_dst = os.path.join(mc_dir, "shaderpacks")
        os.makedirs(mods_dst, exist_ok=True)

        # remove mods do proprio TLauncher que colidem com o pack
        for fname in os.listdir(mods_dst):
            for bad in KNOWN_CONFLICTS:
                if bad in fname.lower():
                    log(f"Removendo mod incompativel encontrado: {fname}")
                    os.remove(os.path.join(mods_dst, fname))

        manifest = _load_manifest(mc_dir)

        # "mods" = os que o servidor tambem roda. "mods-client-only" = coisas
        # como Oculus/Embeddium, que so fazem sentido no seu PC (o servidor
        # dedicado nunca carrega esses arquivos). Os dois viram a mesma pasta
        # mods/ no seu client, mas rastreamos separado pra atualizacao ficar
        # limpa.
        server_mods = _sync_dir(
            os.path.join(tmp, "mods"), mods_dst, manifest.get("mods", set())
        )
        client_only_mods = _sync_dir(
            os.path.join(tmp, "mods-client-only"), mods_dst, manifest.get("client_mods", set())
        )
        shaders = _sync_dir(
            os.path.join(tmp, "shaderpacks"), shaderpacks_dst, manifest.get("shaders", set())
        )

        config_src = os.path.join(tmp, "config")
        os.makedirs(config_dst, exist_ok=True)
        for root, _, files in os.walk(config_src):
            rel = os.path.relpath(root, config_src)
            target_dir = os.path.join(config_dst, rel) if rel != "." else config_dst
            os.makedirs(target_dir, exist_ok=True)
            for fname in files:
                shutil.copy2(os.path.join(root, fname), os.path.join(target_dir, fname))

        _save_manifest(mc_dir, {
            "mods": server_mods,
            "client_mods": client_only_mods,
            "shaders": shaders,
        })

    log(f"Mods ({len(server_mods)}), extras client-only ({len(client_only_mods)}), "
        f"shaders ({len(shaders)}) e config instalados.")


def find_working_java(mc_dir: str) -> str:
    """Procura um Java utilizavel com suporte grafico completo (nao-headless)."""
    candidates = []

    # 1. runtime que o proprio TLauncher/Mojang baixa dentro do .minecraft
    runtime_dir = os.path.join(mc_dir, "runtime")
    if os.path.isdir(runtime_dir):
        for root, dirs, files in os.walk(runtime_dir):
            exe = "javaw.exe" if platform.system() == "Windows" else "java"
            if exe in files and root.endswith(("bin",)):
                candidates.append(os.path.join(root, exe))

    # 2. java do PATH do sistema
    system_java = shutil.which("java")
    if system_java:
        candidates.append(system_java)

    for java_path in candidates:
        if _java_has_graphics(java_path):
            return java_path

    if candidates:
        log("AVISO: nao encontrei um Java com suporte grafico confirmado, usando o primeiro disponivel.")
        return candidates[0]

    raise RuntimeError("Nenhum Java encontrado no sistema.")


def _java_has_graphics(java_path: str) -> bool:
    test_src = (
        'public class T{public static void main(String[] a)throws Exception{'
        'javax.swing.JFrame f=new javax.swing.JFrame();System.out.println("OK");}}'
    )
    with tempfile.TemporaryDirectory() as tmp:
        src_file = os.path.join(tmp, "T.java")
        with open(src_file, "w") as f:
            f.write(test_src)
        try:
            r = subprocess.run(
                [java_path, src_file],
                cwd=tmp, capture_output=True, text=True, timeout=20,
            )
            return "OK" in r.stdout
        except Exception:
            return False


def install_forge_loader(mc_dir: str, java_path: str) -> str:
    """Instala o Forge direto na pasta .minecraft compartilhada (mesma pasta
    que o TLauncher ja usa) - descobrimos que o gameDir do launcher_profiles
    nao isola versions/mods de forma confiavel nesse launcher, entao nem
    tentamos: instalamos tudo direto no lugar unico que o TLauncher realmente
    olha."""
    version_id = f"{MC_VERSION}-forge-{FORGE_VERSION}"
    version_dir = os.path.join(mc_dir, "versions", version_id)
    if os.path.isdir(version_dir):
        log(f"Forge {FORGE_VERSION} ja esta instalado.")
        return version_id

    with tempfile.TemporaryDirectory() as tmp:
        installer_jar = os.path.join(tmp, "forge-installer.jar")
        download(FORGE_INSTALLER_URL, installer_jar)
        log("Instalando Forge (client)...")
        subprocess.run(
            [java_path, "-jar", installer_jar, "--installClient", mc_dir],
            check=True,
        )
    return version_id


def update_launcher_profiles(mc_dir: str, version_id: str, java_path: str):
    profiles_path = os.path.join(mc_dir, "launcher_profiles.json")
    if os.path.isfile(profiles_path):
        with open(profiles_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    else:
        data = {"profiles": {}}

    data.setdefault("profiles", {})
    now = time.strftime("%Y-%m-%dT%H:%M:%S") + "-0000"
    data["profiles"][PROFILE_ID] = {
        "name": PROFILE_NAME,
        "type": "custom",
        "created": now,
        "lastUsed": now,
        "lastVersionId": version_id,
        "javaDir": java_path,
        "icon": "Furnace",
    }

    with open(profiles_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    log(f"Perfil '{PROFILE_NAME}' configurado em launcher_profiles.json.")


# --- servers.dat (NBT binario simplificado, sem dependencias externas) ---

def _write_nbt_string(buf: bytearray, s: str):
    encoded = s.encode("utf-8")
    buf += struct.pack(">h", len(encoded))
    buf += encoded


def server_already_present(mc_dir: str) -> bool:
    servers_dat = os.path.join(mc_dir, "servers.dat")
    if not os.path.isfile(servers_dat):
        return False
    try:
        with open(servers_dat, "rb") as f:
            data = f.read()
        return SERVER_IP.encode("utf-8") in data
    except Exception:
        return False


def append_server_entry(mc_dir: str):
    """Adiciona o servidor ao servers.dat usando um escritor NBT minimo
    caseiro (sem depender de bibliotecas externas)."""
    servers_dat = os.path.join(mc_dir, "servers.dat")

    if server_already_present(mc_dir):
        log("Servidor ja estava cadastrado em servers.dat.")
        return

    if os.path.isfile(servers_dat) and os.path.getsize(servers_dat) > 0:
        # Ja existe uma lista de servidores do usuario - nao arriscamos
        # reescrever/reinterpretar um NBT que nao sabemos parsear com
        # seguranca sem biblioteca externa. Pede pro usuario adicionar
        # manualmente (leva 10 segundos no proprio jogo).
        log(f"Voce ja tem servidores cadastrados. Adicione manualmente no jogo: "
            f"Multiplayer > Add Server > '{SERVER_NAME}' / '{SERVER_IP}'")
        return

    log("Criando servers.dat com o nosso servidor.")
    buf = bytearray()
    buf += b"\x0a"  # TAG_Compound (root)
    _write_nbt_string(buf, "")
    buf += b"\x09"  # TAG_List
    _write_nbt_string(buf, "servers")
    buf += b"\x0a"  # tipo dos itens: TAG_Compound
    buf += struct.pack(">i", 1)  # 1 item
    # entrada do servidor
    buf += b"\x08"
    _write_nbt_string(buf, "name")
    _write_nbt_string(buf, SERVER_NAME)
    buf += b"\x08"
    _write_nbt_string(buf, "ip")
    _write_nbt_string(buf, SERVER_IP)
    buf += b"\x01"
    _write_nbt_string(buf, "acceptTextures")
    buf += b"\x01"
    buf += b"\x00"  # TAG_End do compound do servidor
    buf += b"\x00"  # TAG_End do compound root

    with open(servers_dat, "wb") as f:
        f.write(buf)
    log("Servidor adicionado ao servers.dat (escrita minima).")


def main():
    log("=== Instalador RPG Anime Modpack ===")
    try:
        mc_dir = find_minecraft_dir()
        log(f"Pasta .minecraft: {mc_dir}")

        migrate_old_pack_if_present(mc_dir)

        with tempfile.TemporaryDirectory() as tmp:
            zip_path = os.path.join(tmp, "rpg-anime-modpack.zip")
            download(MODPACK_URL, zip_path)
            install_mods_and_config(mc_dir, zip_path)

        java_path = find_working_java(mc_dir)
        log(f"Java selecionado: {java_path}")

        version_id = install_forge_loader(mc_dir, java_path)
        update_launcher_profiles(mc_dir, version_id, java_path)
        append_server_entry(mc_dir)

        log("")
        log("Tudo pronto! Abra o TLauncher, selecione o perfil "
            f"'{PROFILE_NAME}' e conecte no servidor '{SERVER_NAME}'.")
    except Exception as e:
        log(f"ERRO: {e}")
        input("Pressione Enter para sair...")
        sys.exit(1)

    input("Pressione Enter para sair...")


if __name__ == "__main__":
    main()
