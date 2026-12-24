"""
Model management endpoints
"""

import asyncio

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel
from typing import Optional, Dict, Any
from app.core.guards import bounded_async_client, public_url
from app.services.model_provider import ModelProvider

router = APIRouter()


class AvailableModelsRequest(BaseModel):
    """The keys come in the body of the request."""
    anthropic_key: Optional[str] = None
    openai_key: Optional[str] = None
    google_key: Optional[str] = None
    mistral_key: Optional[str] = None
    ollama_url: str = "http://localhost:11434"
    include_ollama: bool = True


@router.post("/available")
async def get_available_models(request: AvailableModelsRequest) -> Dict[str, Any]:
    """
    Get all available models from all providers.
    Only returns cost-efficient models suitable for cognitive annotation tasks.
    """
    models = await ModelProvider.get_all_models(**request.model_dump())
    
    return {
        'models': models,
        'recommended': ModelProvider.get_recommended_models(),
        'total_count': sum(len(provider_models) for provider_models in models.values())
    }


@router.get("/ollama")
async def get_ollama_models(
    base_url: str = Query("http://localhost:11434", description="Ollama base URL")
):
    """Get available local Ollama models"""
    models = await ModelProvider.get_ollama_models(base_url)
    return {
        'models': models,
        'count': len(models),
        'ollama_url': base_url,
        'connected': len(models) > 0
    }


class CustomEndpointRequest(BaseModel):
    base_url: str
    api_key: Optional[str] = None


@router.post("/custom/test")
async def test_custom_endpoint(request: CustomEndpointRequest):
    """
    Test custom OpenAI-compatible endpoint and discover available models.
    Acts as a proxy to avoid CORS issues.
    """
    import httpx
    
    # Normalize base URL
    api_key = request.api_key
    try:
        async with asyncio.timeout(10):
            base_url = (await asyncio.to_thread(public_url, request.base_url)).rstrip('/')
    except TimeoutError:
        raise HTTPException(status_code=400, detail="The address was not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    
    # Add /v1 if not present
    if not base_url.endswith('/v1'):
        if '/v1/' in base_url:
            # Already has /v1 in path, just normalize
            pass
        else:
            base_url = f"{base_url}/v1"
    
    models_url = f"{base_url}/models"
    
    try:
        headers = {}
        if api_key:
            headers['Authorization'] = f'Bearer {api_key}'
        
        async with asyncio.timeout(30), bounded_async_client(timeout=10.0) as client:
            response = await client.get(models_url, headers=headers)
            response.raise_for_status()
            
            data = response.json()
            models_list = data.get('data', data.get('models', []))
            
            # Convert to our format
            models = [
                {
                    'id': model.get('id', model.get('model', 'unknown')),
                    'name': model.get('id', model.get('model', 'unknown')),
                    'provider': 'custom',
                    'description': model.get('description', 'Custom model'),
                    'contextWindow': model.get('context_length', 8192)
                }
                for model in models_list
            ]
            
            return {
                'success': True,
                'models': models,
                'count': len(models),
                'base_url': base_url.replace('/v1', '')  # Return without /v1
            }
            
    except httpx.HTTPStatusError as e:
        raise HTTPException(
            status_code=e.response.status_code,
            detail=f"The endpoint answered HTTP {e.response.status_code}"
        )
    except httpx.ConnectError:
        raise HTTPException(
            status_code=503,
            detail="Could not connect to endpoint. Check the URL and ensure it's accessible."
        )
    except httpx.TimeoutException:
        raise HTTPException(
            status_code=504,
            detail="Connection timed out. The endpoint may be slow or unreachable."
        )
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to connect: {str(e)}"
        )


@router.get("/info")
async def get_model_info():
    """Get information about model providers and recommendations"""
    return {
        'providers': {
            'anthropic': {
                'name': 'Anthropic',
                'description': 'Claude models - excellent reasoning and analysis',
                'api_key_url': 'https://console.anthropic.com/',
                'recommended_for': ['analyst', 'complex reasoning']
            },
            'openai': {
                'name': 'OpenAI',
                'description': 'GPT models - versatile and powerful',
                'api_key_url': 'https://platform.openai.com/api-keys',
                'recommended_for': ['critic', 'judge', 'general tasks']
            },
            'google': {
                'name': 'Google',
                'description': 'Gemini models - fast with large context windows',
                'api_key_url': 'https://makersuite.google.com/app/apikey',
                'recommended_for': ['fast processing', 'large contexts']
            },
            'mistral': {
                'name': 'Mistral AI',
                'description': 'European models with strong performance',
                'api_key_url': 'https://console.mistral.ai/',
                'recommended_for': ['balanced performance', 'European data privacy']
            },
            'ollama': {
                'name': 'Ollama',
                'description': 'Local models - free, private, no API keys needed',
                'setup_url': 'https://ollama.ai/',
                'recommended_for': ['privacy', 'offline use', 'cost-free']
            }
        },
        'recommended_config': ModelProvider.get_recommended_models(),
        'cost_tiers': {
            'very-low': 'Best for high-volume, simple tasks',
            'low': 'Good balance of cost and performance',
            'medium': 'High quality for complex reasoning',
            'high': 'Maximum capability for critical tasks',
            'free': 'Local Ollama models (requires local setup)'
        }
    }
