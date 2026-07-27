import pathlib

p = pathlib.Path(r'D:\work\devlope\comfyUI_b\ComfyUI\app\webapp\manager.py')
t = p.read_text(encoding='utf-8')

old = 'valid = await execution.validate_prompt(prompt_id, api_prompt, None)\n                if not valid[0]:'

new = '''valid = await execution.validate_prompt(prompt_id, api_prompt, None)
                logging.info(f"WebApp debug: api_prompt_nodes={len(api_prompt)} node_ids={list(api_prompt.keys())} valid={valid[0]} outputs_to_execute={valid[2] if len(valid) > 2 else None}")
                if not valid[0]:'''

count = t.count(old)
print(f'found {count} match(es)')

if count > 0:
    t = t.replace(old, new, 1)
    p.write_text(t, encoding='utf-8')
    print('replaced and saved')
