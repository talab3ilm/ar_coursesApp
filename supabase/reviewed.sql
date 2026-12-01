-- État de relecture des cours (2026-12-01) — à coller dans l'éditeur SQL de Supabase (idempotent),
-- AVANT de relancer tools/publish.py (qui s'arrête si la colonne manque) et avant de déployer le front
-- (src/lib/api.js lit la colonne).
-- reviewed = true  : fichiers relus (-ok) ; false : brouillons tirés du texte officiel de la plateforme,
-- affichés avec le badge « غير مراجع ». Les lignes existantes (publiées depuis des -ok) restent à true.
alter table public.courses add column if not exists reviewed boolean not null default true;
