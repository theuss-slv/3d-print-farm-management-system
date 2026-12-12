"""
Wrapper retrocompatível na raiz — delega para scripts/publicar_release.py.
"""

import sys
from scripts.publicar_release import (
    calcular_nova_versao,
    calcular_sha256_arquivo,
    empacotar_release_zip,
    ler_app_version_config,
    main,
    validar_versao_semver,
)

__all__ = [
    "calcular_nova_versao",
    "calcular_sha256_arquivo",
    "empacotar_release_zip",
    "ler_app_version_config",
    "validar_versao_semver",
    "main",
]

if __name__ == "__main__":
    sys.exit(main())
