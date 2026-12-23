-- =====================================================================
-- SCHEMA RELACIONAL POSTGRESQL - SISTEMA SAAS DE GESTÃO DE ESTOQUE
-- =====================================================================

-- 1. TABELA DE CONFIGURAÇÕES GERAIS DO SISTEMA
CREATE TABLE IF NOT EXISTS configuracoes (
    chave VARCHAR(100) PRIMARY KEY,
    valor TEXT,
    descricao TEXT,
    atualizado_em TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

-- 2. TABELA DE SETORES / DEPARTAMENTOS
CREATE TABLE IF NOT EXISTS setores (
    id SERIAL PRIMARY KEY,
    nome VARCHAR(100) UNIQUE NOT NULL,
    ativo BOOLEAN DEFAULT TRUE,
    criado_em TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

-- 3. TABELA DE TURNOS OPERACIONAIS
CREATE TABLE IF NOT EXISTS turnos (
    id SERIAL PRIMARY KEY,
    nome VARCHAR(50) UNIQUE NOT NULL,
    hora_inicio TIME NOT NULL,
    hora_fim TIME NOT NULL,
    ativo BOOLEAN DEFAULT TRUE
);

-- 4. TABELA DE ADMINISTRADORES
CREATE TABLE IF NOT EXISTS admins (
    id SERIAL PRIMARY KEY,
    usuario VARCHAR(80) UNIQUE NOT NULL,
    senha_hash TEXT NOT NULL,
    tentativas INT DEFAULT 0,
    bloqueado BOOLEAN DEFAULT FALSE,
    conta_master BOOLEAN DEFAULT FALSE,
    papel VARCHAR(32) NOT NULL DEFAULT 'operador',
    trocar_senha BOOLEAN DEFAULT FALSE,
    criado_em TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

-- 5. TABELA DE CHAVES DE API (INTEGRAÇÃO & GESTÃO DE TI)
CREATE TABLE IF NOT EXISTS api_keys (
    id SERIAL PRIMARY KEY,
    nome VARCHAR(100) NOT NULL,
    key_prefix VARCHAR(16) NOT NULL,
    key_hash TEXT UNIQUE NOT NULL,
    escopo VARCHAR(30) NOT NULL DEFAULT 'read' CHECK (escopo IN ('read', 'read_write')),
    ativo BOOLEAN DEFAULT TRUE,
    ultimo_uso TIMESTAMPTZ,
    criado_por VARCHAR(80) DEFAULT 'sistema',
    criado_em TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

-- 6. TABELA DE PRODUTOS / INSUMOS DE IMPRESSÃO 3D
CREATE TABLE IF NOT EXISTS produtos (
    id SERIAL PRIMARY KEY,
    codigo_fornecedor VARCHAR(50) UNIQUE NULL,
    codigo_interno VARCHAR(50) UNIQUE NOT NULL,
    descricao VARCHAR(200) NOT NULL,
    categoria VARCHAR(80) DEFAULT 'Geral',
    material_tipo VARCHAR(50) DEFAULT 'Geral',
    cor VARCHAR(40) NULL,
    unidade_medida VARCHAR(10) DEFAULT 'UN',
    peso_carretel_vazio_g NUMERIC(10,3) DEFAULT 0,
    estoque_atual NUMERIC(12,3) DEFAULT 0,
    estoque_minimo NUMERIC(12,3) DEFAULT 0,
    estoque_critico NUMERIC(12,3) DEFAULT 0,
    sensivel_umidade BOOLEAN DEFAULT FALSE,
    ativo BOOLEAN DEFAULT TRUE,
    atualizado_em TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

-- 7. TABELA DE PEDIDOS (KANBAN DE SEPARAÇÃO)
CREATE TABLE IF NOT EXISTS pedidos (
    id SERIAL PRIMARY KEY,
    criado_em TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    turno_id INT REFERENCES turnos(id) ON DELETE SET NULL,
    turno_nome VARCHAR(50) NOT NULL,
    setor_id INT REFERENCES setores(id) ON DELETE SET NULL,
    setor_nome VARCHAR(100) NOT NULL,
    equipamento VARCHAR(80) NULL,
    solicitante VARCHAR(100) NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'pendente' CHECK (status IN ('pendente', 'em_separacao', 'realizado', 'cancelado')),
    operador_separacao VARCHAR(80),
    separado_em TIMESTAMPTZ,
    entregue_em TIMESTAMPTZ,
    exportado BOOLEAN DEFAULT FALSE
);

-- 8. ITENS DO PEDIDO
CREATE TABLE IF NOT EXISTS itens_pedido (
    id SERIAL PRIMARY KEY,
    pedido_id INT NOT NULL REFERENCES pedidos(id) ON DELETE CASCADE,
    produto_id INT REFERENCES produtos(id) ON DELETE SET NULL,
    codigo VARCHAR(50) NOT NULL,
    produto_descricao VARCHAR(200) NOT NULL,
    qtd NUMERIC(12,3) NOT NULL,
    medida VARCHAR(10) DEFAULT 'UN'
);

-- 9. LEDGER IMUTÁVEL DE MOVIMENTAÇÕES DE ESTOQUE
CREATE TABLE IF NOT EXISTS movimentacoes_estoque (
    id SERIAL PRIMARY KEY,
    produto_id INT NOT NULL REFERENCES produtos(id) ON DELETE RESTRICT,
    tipo VARCHAR(20) NOT NULL CHECK (tipo IN ('ENTRADA', 'SAIDA', 'AJUSTE')),
    quantidade NUMERIC(12,3) NOT NULL,
    saldo_anterior NUMERIC(12,3) NOT NULL,
    saldo_posterior NUMERIC(12,3) NOT NULL,
    motivo TEXT,
    pedido_id INT REFERENCES pedidos(id) ON DELETE SET NULL,
    operador VARCHAR(80) NOT NULL,
    criado_em TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

-- 10. TABELA DE AUDITORIA DE SISTEMA
CREATE TABLE IF NOT EXISTS auditoria (
    id SERIAL PRIMARY KEY,
    data_hora TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    usuario VARCHAR(80) NOT NULL,
    origem VARCHAR(30) NOT NULL DEFAULT 'DESKTOP' CHECK (origem IN ('DESKTOP', 'WEB', 'API')),
    acao TEXT NOT NULL,
    detalhes JSONB
);

-- 11. TABELA DE WEBHOOKS (NOTIFICAÇÕES DE EVENTOS OUTGOING)
CREATE TABLE IF NOT EXISTS webhooks (
    id SERIAL PRIMARY KEY,
    nome VARCHAR(100) NOT NULL,
    url VARCHAR(500) NOT NULL,
    eventos TEXT NOT NULL, -- Lista de eventos separados por vírgula (ex: 'pedido.criado,pedido.realizado,estoque.baixo,filamento.critico,checklist.realizado,maquina.alerta')
    secret_token VARCHAR(120),
    ativo BOOLEAN DEFAULT TRUE,
    criado_em TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

-- 12. TABELA DE IMPRESSORAS 3D (FROTA DE MANUFATURA ADITIVA)
CREATE TABLE IF NOT EXISTS impressoras (
    id SERIAL PRIMARY KEY,
    codigo VARCHAR(40) UNIQUE NOT NULL,
    nome VARCHAR(100) NOT NULL,
    tecnologia VARCHAR(20) NOT NULL DEFAULT 'FDM' CHECK (tecnologia IN ('FDM', 'SLA')),
    setor_id INTEGER REFERENCES setores(id) ON DELETE SET NULL,
    status_operacional VARCHAR(30) NOT NULL DEFAULT 'disponivel' CHECK (status_operacional IN ('disponivel', 'imprimindo', 'alerta', 'manutencao', 'offline')),
    filamento_atual_id INTEGER REFERENCES produtos(id) ON DELETE SET NULL,
    nivel_filamento_status VARCHAR(20) NOT NULL DEFAULT 'suficiente' CHECK (nivel_filamento_status IN ('suficiente', 'acabando', 'sem_filamento')),
    ultimo_checklist_em TIMESTAMPTZ,
    ativo BOOLEAN DEFAULT TRUE,
    criado_em TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

-- 13. TABELA DE CHECKLISTS OPERACIONAIS DE MÁQUINAS
CREATE TABLE IF NOT EXISTS checklists_maquinas (
    id SERIAL PRIMARY KEY,
    impressora_id INTEGER NOT NULL REFERENCES impressoras(id) ON DELETE CASCADE,
    turno_id INTEGER REFERENCES turnos(id) ON DELETE SET NULL,
    turno_nome VARCHAR(50) NOT NULL,
    momento VARCHAR(30) NOT NULL DEFAULT 'pre_impressao' CHECK (momento IN ('pre_impressao', 'troca_turno', 'pos_manutencao')),
    operador VARCHAR(100) NOT NULL,
    filamento_produto_id INTEGER REFERENCES produtos(id) ON DELETE SET NULL,
    nivel_filamento VARCHAR(20) NOT NULL DEFAULT 'suficiente' CHECK (nivel_filamento IN ('suficiente', 'acabando', 'sem_filamento')),
    peso_estimado_carretel_g NUMERIC(10, 2),
    temp_bico_atual NUMERIC(6, 2),
    temp_bico_alvo NUMERIC(6, 2),
    temp_mesa_atual NUMERIC(6, 2),
    temp_mesa_alvo NUMERIC(6, 2),
    temperatura_ok BOOLEAN DEFAULT TRUE,
    nivelamento_ok BOOLEAN DEFAULT TRUE,
    limpeza_mesa_cuba_ok BOOLEAN DEFAULT TRUE,
    extrusora_bico_ok BOOLEAN DEFAULT TRUE,
    correias_eixos_ok BOOLEAN DEFAULT TRUE,
    estado_geral VARCHAR(20) NOT NULL DEFAULT 'aprovada' CHECK (estado_geral IN ('aprovada', 'atencao', 'reprovada')),
    observacoes TEXT,
    criado_em TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

-- ÍNDICES DE PERFORMANCE
CREATE INDEX IF NOT EXISTS idx_pedidos_status ON pedidos(status);
CREATE INDEX IF NOT EXISTS idx_pedidos_criado_em ON pedidos(criado_em);
CREATE INDEX IF NOT EXISTS idx_pedidos_exportado ON pedidos(exportado);
CREATE INDEX IF NOT EXISTS idx_pedidos_equipamento ON pedidos(equipamento);
CREATE INDEX IF NOT EXISTS idx_itens_pedido_pedido_id ON itens_pedido(pedido_id);
CREATE INDEX IF NOT EXISTS idx_itens_pedido_produto_id ON itens_pedido(produto_id);
CREATE INDEX IF NOT EXISTS idx_produtos_codigo_interno ON produtos(codigo_interno);
CREATE INDEX IF NOT EXISTS idx_produtos_material ON produtos(material_tipo);
CREATE INDEX IF NOT EXISTS idx_produtos_ativo ON produtos(ativo);
CREATE INDEX IF NOT EXISTS idx_movimentacoes_produto_id ON movimentacoes_estoque(produto_id);
CREATE INDEX IF NOT EXISTS idx_movimentacoes_criado_em ON movimentacoes_estoque(criado_em);
CREATE INDEX IF NOT EXISTS idx_auditoria_data_hora ON auditoria(data_hora);
CREATE INDEX IF NOT EXISTS idx_api_keys_key_hash ON api_keys(key_hash);
CREATE INDEX IF NOT EXISTS idx_webhooks_ativo ON webhooks(ativo);
CREATE INDEX IF NOT EXISTS idx_impressoras_status ON impressoras(status_operacional);
CREATE INDEX IF NOT EXISTS idx_impressoras_ativo ON impressoras(ativo);
CREATE INDEX IF NOT EXISTS idx_checklists_impressora_id ON checklists_maquinas(impressora_id);
CREATE INDEX IF NOT EXISTS idx_checklists_estado_geral ON checklists_maquinas(estado_geral);
CREATE INDEX IF NOT EXISTS idx_checklists_criado_em ON checklists_maquinas(criado_em);

-- 12. VIEW ANALÍTICA PARA MÓDULO DE IA (GEMINI)
CREATE OR REPLACE VIEW vw_historico_pedidos AS
SELECT
    p.id AS pedido_id,
    p.criado_em AS data_hora,
    TO_CHAR(p.criado_em, 'TMDay') AS dia_semana,
    p.turno_nome AS turno,
    p.setor_nome AS setor,
    p.equipamento,
    COALESCE(p.operador_separacao, p.solicitante) AS operador,
    i.produto_id,
    i.codigo,
    i.produto_descricao AS produto,
    i.qtd,
    i.medida,
    p.status
FROM itens_pedido i
JOIN pedidos p ON p.id = i.pedido_id
WHERE p.status <> 'cancelado';
