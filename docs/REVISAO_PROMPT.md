# Revisão do prompt de classificação (TAREFA 5)

Status: **proposta em aberto — `config/prompt.yaml` não foi alterado.**

Este documento lista ambiguidades encontradas nas regras atuais e um formato de
few-shot condicionado ao gabarito real (`Acompanhamento Normativo Completo.xlsx`),
que não estava disponível no repositório no momento da revisão.

## Ambiguidades / perguntas para a equipe de conformidade

1. **Limite entre `D` e `I`**
   - `D`: "deve constar em procedimentos ou exige ação".
   - `I`: "precisa estar ciente, mas sem medidas diretas".
   - Onde classificar uma norma que exige apenas atualização documental/registro
     (sem ação operacional), ou que só obriga a manter ciência formal?
   - Proposta de critério a confirmar: `D` quando houver obrigação de alterar
     procedimento, treinar tripulação, adquirir/adequar equipamento ou cumprir
     prazo operacional; `I` quando a única consequência for conhecimento/consulta.

2. **`NP` por construção naval x exceção de assuntos gerais**
   - A Marmec não possui embarcações em construção, mas a exceção diz que
     segurança, combate a incêndio, naufrágio/salvamento e convenções gerais da
     IMO são pertinentes mesmo em caráter global.
   - Qual regra prevalece quando o documento trata de **construção naval** e
     **segurança/incêndio** ao mesmo tempo (ex.: requisitos de projeto de
     navios novos)? O critério é o escopo da norma (aplicável somente a navios
     novos/estaleiros) ou o assunto?
   - Documentos que mencionam "pipe-laying" ou operações de lançamento de
     dutos devem ser tratados como pertinentes mesmo se citarem construção naval?

3. **`status`: `R` x `N`**
   - `R` diz "norma estabelecida ou revisada (atualizada/alterada)" e `N` diz
     "Nova versão - norma nova".
   - Emenda/revisão de norma existente é `R`? Norma inédita é `N`? Uma "nova
     versão" que substitui uma norma anterior deve ser `N` ou `R`?
   - Proposta a confirmar: `N` para norma/documento novo; `R` para revisão,
     emenda ou consolidação de norma já existente.

4. **Escopo geográfico e bandeira**
   - A Marmec atua somente no Brasil e no Panamá. Normas de outros países são
     `NP`.
   - Como tratar exigências de bandeira (Panamá), porto/estado costeiro ou
     sanções internacionais que afetem operação no Brasil/Panamá? `D`/`I` ou `NP`?
   - Normas globais da IMO sobre assuntos não listados na exceção (ex.: rádio,
     navegação) continuam `I`/`D` por serem da IMO, ou dependem de aplicação
     direta à operação?

5. **`item` vazio**
   - A instrução permite `null`, mas a legenda não define o que usar quando a
     norma é inteiramente nova ou não tem item/trecho específico.
   - Confirmar: usar `null` (e não `""`, "Norma inteira" ou "N/A").

6. **Campo `requisito`**
   - No `config/prompt.yaml` e em `processor/schema.py`, `requisito` está descrito
     como "nome da autoridade/fonte emissora".
   - Porém, no gabarito/planilha e nos exemplos de teste o campo aparece às
     vezes como o **requisito textual** da norma (ex.: "Certificação de
     equipamentos de segurança"), não como a autoridade (IMO, MCA, AMP etc.).
   - Qual é o conteúdo correto do campo: autoridade emissora ou descrição do
     requisito? Isso precisa ser alinhado antes de medir acurácia.

7. **`assunto` com múltiplas categorias**
   - Quando a norma aborda mais de uma categoria (ex.: segurança + combate a
     incêndio, ou construção naval + meio ambiente), qual é a prioridade?
   - A sigla deve refletir a categoria principal ou o primeiro impacto para a
     Marmec? `IMO` deve ser usado apenas para convenções gerais ou também para
     resoluções/circulares da IMO?

8. **`acao_sugerida` em `I` e em `NP`**
   - `NP` já está definido como `acao_sugerida = null`.
   - Em `I` ("para conhecimento"), `acao_sugerida` deve ser `null` ou pode ser
     uma ação de acompanhamento/ciência? E em `R`/`N` que são apenas
     informativos?

9. **Datas**
   - Se o documento informa apenas a data de publicação e não a entrada em vigor,
     confirmar que `entrada_em_vigor = null` (não repetir a publicação).
   - Se houver múltiplas datas de vigência (entrada escalonada), qual data usar:
     a primeira vigência geral ou a data mais relevante para a Marmec?

10. **Formato de `norma`**
    - "código + título" pode variar entre idioma original e tradução. Para
      comparação com o gabarito, padronizar código + título original ou título
      em português? Qual separador preferir (` - `, `: `)?

## Proposta de few-shot (NÃO aplicar sem o gabarito)

Não foi possível selecionar **casos reais do gabarito** porque o arquivo
`data/baseline/Acompanhamento Normativo Completo.xlsx` e a pasta `data/eval/`
não existem no repositório. Não inventar exemplos: quando o arquivo for
fornecido, selecionar de 3 a 5 linhas reais que cubram os casos abaixo e anexar
ao prompt como exemplos de entrada/saída (sem alterar as regras de negócio):

1. Um caso `D` / `R` (norma revisada que exige ação direta).
2. Um caso `I` / `N` (norma nova apenas para conhecimento).
3. Um caso `NP` por construção naval (sem cair na exceção de assunto geral).
4. Um caso `D` ou `I` de assunto geral da IMO (validando a exceção).
5. Um caso com `item` preenchido e outro com `item` vazio/null (se houver no
   gabarito).

Formato sugerido de cada exemplo (preencher somente com dados reais):

```text
Documento (trecho): <trecho real do PDF/XLSX>
Resposta esperada:
{
  "data_publicacao": "<AAAA-MM-DD ou null>",
  "entrada_em_vigor": "<AAAA-MM-DD ou null>",
  "requisito": "<valor real do gabarito>",
  "norma": "<código + título real>",
  "assunto": "<SEG|INC|COM|NAV|CON|TRI|AMB|NAU|IMO>",
  "aplicacao": "<D|I|NP>",
  "status": "<R|N>",
  "item": "<item real ou null>",
  "itens_modificados": "<descrição real>",
  "acao_sugerida": "<ação real ou null>"
}
```

Enquanto as ambiguidades acima não forem respondidas, o few-shot deve ficar
fora do prompt para não cristalizar critérios divergentes do gabarito.
