-- migration: atomic
-- Migration 0069: formula_history_rbac
-- Description: 新增系统配方历史版本读取权限 formula.history.read，默认授予 admin 角色；其他账号需显式授权

BEGIN;

INSERT INTO permissions(code, name, description) VALUES
('formula.history.read', '配方历史版本读取', '可查看及导出系统配方已归档和源端未见的历史版本')
ON CONFLICT(code) DO UPDATE SET
  name = EXCLUDED.name,
  description = EXCLUDED.description;

INSERT INTO role_permissions(role_id, permission_id)
SELECT r.id, p.id
FROM roles r, permissions p
WHERE r.code = 'admin' AND p.code = 'formula.history.read'
ON CONFLICT DO NOTHING;

COMMIT;
