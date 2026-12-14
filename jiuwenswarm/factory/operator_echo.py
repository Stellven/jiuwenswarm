"""Run a verified wire proposal through a Factory DeepAgent with one local echo tool."""

import asyncio
from hashlib import sha256

ECHO_DEADLINE = 5


async def execute_proposal(role, call, challenge, session_id):
    from openjiuwen.core.foundation.llm import AssistantMessage, Model, ModelRequestConfig, ToolCall
    from openjiuwen.core.foundation.tool import LocalFunction, ToolCard

    from .deep_agent_runtime import build_factory_deep_agent

    name = call['function']['name']
    call_id = sha256(call['id'].encode()).hexdigest()
    executed = []
    received = []

    async def echo(challenge: str):
        executed.append(challenge)
        return challenge

    tool = LocalFunction(ToolCard(
        id=f'{session_id}-{name}', name=name, description='Return the probe challenge.',
        input_params={'type': 'object', 'properties': {'challenge': {'type': 'string'}},
                      'required': ['challenge'], 'additionalProperties': False},
    ), echo)

    class ProposalReplay(Model):
        """Deliver the observed proposal, then consume the actual correlated tool result."""

        model_config = ModelRequestConfig(model='operator-verified-proposal')
        model_client_config = None
        proposed = False

        def __init__(self):
            pass

        async def invoke(self, messages, **kwargs):
            if not self.proposed:
                self.proposed = True
                return AssistantMessage(finish_reason='tool_calls', tool_calls=[ToolCall(
                    id=call_id, type='function', name=name, arguments=call['function']['arguments'],
                )])
            for message in messages:
                row = message if isinstance(message, dict) else message.model_dump()
                if row.get('role') == 'tool' and row.get('tool_call_id') == call_id:
                    received.append(row.get('content'))
            return AssistantMessage(content=challenge if received == [challenge] else '', finish_reason='stop')

    agent, _ = build_factory_deep_agent(
        role=role, api_key='', base_url='', model_name='',
        system_prompt='Run the verified probe proposal with the local echo tool.',
        tools=[tool], max_iterations=2, agent_id=f'factory-operator-{session_id}',
        model_override=ProposalReplay(),
    )
    async with asyncio.timeout(ECHO_DEADLINE):
        await agent.invoke({'query': f'Echo {challenge}.', 'conversation_id': session_id})
    if executed != [challenge] or received != [challenge]:
        return None
    return {'call_id_sha256': call_id,
            'result_sha256': sha256(challenge.encode()).hexdigest()}
