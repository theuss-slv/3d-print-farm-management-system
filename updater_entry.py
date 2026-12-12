"""
Ponto de entrada retrocompatível do Atualizador Seguro (AtualizadorEstoque.exe).
Reexporta integralmente o motor zero-friction implementado em updater.py.
"""

from updater import (  # noqa: F401
    ARQUIVOS_PRESERVADOS,
    EXECUTAVEIS_GERENCIADOS,
    PADROES_PRESERVADOS,
    PASTAS_PRESERVADAS,
    baixar_asset_github,
    calcular_sha256_arquivo,
    comparar_versoes_semver,
    consultar_ultima_release_github,
    copiar_pacote_atualizacao,
    criar_backup_pre_update,
    deve_preservar_caminho,
    encerrar_processo,
    executar_migracoes_pos_update,
    extrair_zip_atualizacao_segura,
    iniciar_interface_atualizador,
    localizar_executavel_para_reinicio,
    localizar_zip_atualizacao_local,
    processo_em_execucao,
    reiniciar_executavel,
    verificar_integridade_zip,
)

if __name__ == "__main__":
    iniciar_interface_atualizador()
