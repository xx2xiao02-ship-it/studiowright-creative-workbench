"""Resolve the model identifiers accepted by the workbench."""
MODELS={level:'gemini-3.8-flash-'+level for level in ('low','medium','high')}
DEFAULT=MODELS['medium']
FLASH_FAMILY='gemini-3.8-flash'
NEON_FAMILY='gemini-4-neon'
HELIUM_FAMILY='gemini-helium'
HYDROGEN_FAMILY='gemini-4-hydrogen'
CARBON_FAMILY='gemini-4-carbon'
ARGON_FAMILY='gemini-4-argon'
CLAUDE_SONNET_FAMILY='claude-sonnet-5-5'
CLAUDE_OPUS_FAMILY='claude-opus-5-5'
GPT_OSS_FAMILY='gpt-oss-120b'
DEFAULT_TEXT_MODEL=HYDROGEN_FAMILY+'-medium'
STANDARD_LEVELS=('low','medium','high')
THOUGHT_LEVELS=(*STANDARD_LEVELS,'xhigh')
ADVANCED_FAMILIES={
    NEON_FAMILY: ('Gemini 4 Neon', 'high', THOUGHT_LEVELS),
    HELIUM_FAMILY: ('Gemini Helium', 'high', THOUGHT_LEVELS),
    HYDROGEN_FAMILY: ('Gemini 4 Hydrogen', 'high', THOUGHT_LEVELS),
    CARBON_FAMILY: ('Gemini 4 Carbon', 'medium', STANDARD_LEVELS),
    ARGON_FAMILY: ('Gemini 4 Argon', 'medium', STANDARD_LEVELS),
    CLAUDE_SONNET_FAMILY: ('Claude Sonnet 5.5', 'medium', STANDARD_LEVELS),
    CLAUDE_OPUS_FAMILY: ('Claude Opus 5.5', 'medium', STANDARD_LEVELS),
    GPT_OSS_FAMILY: ('GPT-OSS 120B', 'medium', ('medium',)),
}
FIXED_MODELS={
    'gemini-pro-orchestrator': 'Orchestrator · 默认',
    'gemini-pro-orchestrator-neon': 'Orchestrator · Neon',
    'gemini-pro-orchestrator-argon': 'Orchestrator · Argon',
}
ADVANCED_MODELS={f'{family}-{level}' for family, (_, _, levels) in ADVANCED_FAMILIES.items()
                 for level in levels} | FIXED_MODELS.keys()
PARTNER_FAMILIES={CLAUDE_SONNET_FAMILY, CLAUDE_OPUS_FAMILY, GPT_OSS_FAMILY}


def model_family(model):
    return model if model in FIXED_MODELS else model.rsplit('-',1)[0]


def resolve(model=None,effort=None):
    if isinstance(model,str):
        if model in FIXED_MODELS:
            if effort is not None:
                raise ValueError('该模型的思考等级固定，请省略 effort。')
            return model
        if model in ADVANCED_FAMILIES or model in ADVANCED_MODELS:
            family,level=(model,None) if model in ADVANCED_FAMILIES else model.rsplit('-',1)
            _, default, levels=ADVANCED_FAMILIES[family]
            if effort is not None and (effort not in levels or (level is not None and level!=effort)):
                raise ValueError('模型与思考等级不一致或超出可用范围。')
            return f'{family}-{effort or level or default}'
        if model == FLASH_FAMILY:
            model=DEFAULT
    if model not in (None,'',DEFAULT,*MODELS.values()):raise ValueError('请选择工作台支持的 Gemini 模型。')
    if effort is not None and (not isinstance(effort,str) or effort not in MODELS):
        return DEFAULT
    if effort and model not in (None,'',DEFAULT,MODELS[effort]):raise ValueError('model 与 effort 不一致。')
    return MODELS[effort] if effort else model or DEFAULT


def text_model_options(advanced=()):
    families=ADVANCED_FAMILIES
    available=set(advanced)
    options=[{'id':model,'family':family,'label':label,'effort':effort}
             for family,(label,_,levels) in families.items() for effort in levels
             if (model:=f'{family}-{effort}') in available]
    for option in options:
        if option['family'] in PARTNER_FAMILIES:
            option['quota_group']='partner'
    options.extend({'id':model,'family':model,'label':label,'effort':None}
                   for model,label in FIXED_MODELS.items() if model in available)
    return options


def resolve_hydrogen_fallback(model):
    if model is None or model is False:
        return model
    if model==FLASH_FAMILY or model in MODELS.values():
        return resolve(HYDROGEN_FAMILY,resolve(model).rsplit('-',1)[1])
    if model==HYDROGEN_FAMILY:
        return DEFAULT_TEXT_MODEL
    if not isinstance(model,str) or model not in ADVANCED_MODELS or model_family(model)!=HYDROGEN_FAMILY:
        raise ValueError('fallback_model 必须为受支持的 Hydrogen 型号，或设为 false 关闭保底。')
    return model
