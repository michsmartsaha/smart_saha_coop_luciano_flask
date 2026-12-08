-- ============================================================
-- Migration : Ajout des attributs de cultures à la table parcels
-- Attributs :
--   - main_crop : Culture principale (OBLIGATOIRE / NOT NULL)
--   - second_crop : Culture secondaire (Facultatif / Nullable)
--   - third_crop : Troisième culture / Tertiaire (Facultatif / Nullable)
-- ============================================================

-- 1. Ajout des colonnes
alter table public.parcels
add column if not exists main_crop text,
add column if not exists second_crop text,
add column if not exists third_crop text;

-- 2. Remplissage par défaut des parcelles existantes (avec la culture de leur coopérative ou 'café')
update public.parcels p
set main_crop = coalesce(
    (select c.main_crop from public.cooperatives c where c.uuid = p.cooperative_id),
    'café'
)
where p.main_crop is null or trim(p.main_crop) = '';

-- 3. Application de la contrainte NOT NULL sur main_crop
alter table public.parcels
alter column main_crop set not null;

-- 4. Mise à jour de la fonction RPC insert_parcel
create or replace function public.insert_parcel(
    p_cooperative_id uuid,
    p_farmer_id uuid,
    p_geom jsonb,
    p_owner uuid,
    p_name text default null,
    p_main_crop text default 'café',
    p_second_crop text default null,
    p_third_crop text default null
)
returns public.parcels
language plpgsql
security definer
set search_path = public
as $$
declare
    v_parcel public.parcels;
begin

    -- L'utilisateur connecté doit être le propriétaire demandé
    if auth.uid() is null
       or auth.uid() <> p_owner then

        raise exception 'Utilisateur non autorisé';
    end if;

    -- La coopérative doit appartenir à l'utilisateur
    if not exists (
        select 1
        from public.cooperatives
        where uuid = p_cooperative_id
          and owner = auth.uid()
    ) then

        raise exception 'Coopérative non autorisée';
    end if;

    -- L'agriculteur doit appartenir à cette coopérative
    if not exists (
        select 1
        from public.farmers
        where uuid = p_farmer_id
          and cooperative_id = p_cooperative_id
          and owner = auth.uid()
    ) then

        raise exception 'Agriculteur non autorisé';
    end if;

    if p_main_crop is null or trim(p_main_crop) = '' then
        raise exception 'La culture principale est obligatoire';
    end if;

    insert into public.parcels (
        cooperative_id,
        farmer_id,
        geom,
        owner,
        name,
        main_crop,
        second_crop,
        third_crop
    )
    values (
        p_cooperative_id,
        p_farmer_id,
        ST_SetSRID(
            ST_GeomFromGeoJSON(p_geom::text),
            4326
        ),
        p_owner,
        p_name,
        trim(p_main_crop),
        nullif(trim(p_second_crop), ''),
        nullif(trim(p_third_crop), '')
    )
    returning * into v_parcel;

    return v_parcel;

end;
$$;

-- 5. Mise à jour de la fonction RPC get_parcel_details
create or replace function public.get_parcel_details(
    p_parcel_id uuid,
    p_cooperative_id uuid
)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
    v_parcel jsonb;
begin

    select jsonb_build_object(
        'uuid', p.uuid,
        'cooperative_id', p.cooperative_id,
        'farmer_id', p.farmer_id,
        'name', p.name,
        'area_ha', p.area_ha,
        'owner', p.owner,
        'created_at', p.created_at,
        'main_crop', p.main_crop,
        'second_crop', p.second_crop,
        'third_crop', p.third_crop,
        'geom', ST_AsGeoJSON(p.geom)::jsonb,
        'cooperative', (
            select jsonb_build_object(
                'uuid', c.uuid,
                'name', c.name,
                'president_name', c.president_name,
                'main_crop', c.main_crop
            )
            from public.cooperatives c
            where c.uuid = p.cooperative_id
        ),
        'farmer', (
            select jsonb_build_object(
                'uuid', f.uuid,
                'full_name', f.full_name,
                'gender', f.gender,
                'year_of_birth', f.year_of_birth,
                'id_card', f.id_card,
                'phone', f.phone,
                'status', f.status
            )
            from public.farmers f
            where f.uuid = p.farmer_id
        )
    )
    into v_parcel
    from public.parcels p
    where p.uuid = p_parcel_id
      and p.cooperative_id = p_cooperative_id;

    return v_parcel;

end;
$$;

