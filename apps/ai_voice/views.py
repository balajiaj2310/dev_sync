import os
import json
import uuid
import html
import base64
import logging
from django.conf import settings
from django.http import HttpResponse
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status, permissions
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser

from apps.repositories.models import Repository
from apps.pulls.models import PullRequest
from apps.security.throttles import VoiceAIRateThrottle
from .models import AIMentorConversation, AIMentorMessage
from backend.ai import voice_ai as backend_voice_ai

logger = logging.getLogger(__name__)


def _check_gemini_key():
    key = getattr(settings, 'GEMINI_API_KEY', '') or os.environ.get('GEMINI_API_KEY', '')
    if not key or not key.strip():
        return False, Response(
            {"error": "Gemini API key is not configured.", "code": "GEMINI_NOT_CONFIGURED"},
            status=status.HTTP_503_SERVICE_UNAVAILABLE
        )
    return True, key.strip()


def _get_or_create_conversation(user, conversation_id=None, repo='devsync-core', branch='main', title=None):
    """
    Safely retrieves a conversation verifying ownership, or creates a new one.
    """
    auth_user = user if (user and user.is_authenticated) else None

    if conversation_id:
        try:
            conv = AIMentorConversation.objects.get(id=conversation_id)
            # Enforce privacy / ownership check if authenticated
            if auth_user and conv.user and conv.user != auth_user:
                # Unauthorized access to other user's conversation
                conv = AIMentorConversation.objects.create(
                    user=auth_user,
                    repo=repo or 'devsync-core',
                    branch=branch or 'main',
                    title=title or 'New AI Mentor Session'
                )
            return conv
        except (AIMentorConversation.DoesNotExist, ValueError):
            pass

    return AIMentorConversation.objects.create(
        user=auth_user,
        repo=repo or 'devsync-core',
        branch=branch or 'main',
        title=title or 'New AI Mentor Session'
    )


class AIMentorChatView(APIView):
    """
    Unified AI Mentor text chat endpoint with multi-turn conversation memory.
    Supports both authenticated and anonymous/guest sessions.
    """
    permission_classes = [permissions.AllowAny]
    throttle_classes = [VoiceAIRateThrottle]

    def post(self, request):
        data = request.data or {}
        message = str(data.get('message', data.get('prompt', ''))).strip()
        if not message:
            return Response({"ok": False, "error": "Message cannot be empty.", "code": "EMPTY_MESSAGE"}, status=status.HTTP_400_BAD_REQUEST)

        repo = str(data.get('repo', 'devsync-core'))[:64]
        branch = str(data.get('branch', 'main'))[:64]
        voice_name = str(data.get('voiceName', 'Puck'))
        conversation_id = data.get('conversationId')

        # Load or create conversation
        conv = _get_or_create_conversation(request.user, conversation_id=conversation_id, repo=repo, branch=branch)

        # Retrieve recent conversation history
        past_messages = list(conv.messages.order_by('created_at')[:10])
        history_list = []
        for m in past_messages:
            history_list.append({
                "role": "user" if m.role == 'user' else "mentor",
                "content": m.content
            })

        # Build grounded workspace instruction
        context_instruction = backend_voice_ai.build_system_instruction(
            user_profile={'username': request.user.username if request.user.is_authenticated else 'Developer'},
            active_repo=repo,
            active_branch=branch
        )

        # Process chat query
        result = backend_voice_ai.process_mentor_chat(
            message=message,
            history=history_list,
            context_instruction=context_instruction,
            voice_name=voice_name,
            generate_audio=True
        )

        reply = result.get('reply', 'DevSync AI Mentor responded.')
        audio_b64 = result.get('audioBase64', '')
        mime_type = result.get('mimeType', 'audio/wav')

        # Persist messages in database
        try:
            AIMentorMessage.objects.create(
                conversation=conv,
                role='user',
                content=message
            )
            AIMentorMessage.objects.create(
                conversation=conv,
                role='mentor',
                content=reply,
                audio_base64=audio_b64 or ''
            )

            # Auto-title conversation on first turn
            if conv.title == 'New AI Mentor Session' or not conv.title:
                conv.title = message[:48] + ('...' if len(message) > 48 else '')
                conv.save(update_fields=['title', 'updated_at'])
        except Exception as e:
            logger.warning(f"Failed to persist mentor chat messages: {e}")

        return Response({
            "ok": True,
            "reply": reply,
            "audioBase64": audio_b64,
            "mimeType": mime_type,
            "conversationId": str(conv.id),
            "source": result.get('source', 'gemini')
        })


class AIMentorVoiceUploadView(APIView):
    """
    Push-to-talk voice recording endpoint.
    Receives recorded microphone audio (WebM, WAV, OGG), transcribes,
    understands developer question, and generates spoken speech answer.
    """
    permission_classes = [permissions.AllowAny]
    throttle_classes = [VoiceAIRateThrottle]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def post(self, request):
        audio_file = request.FILES.get('audio')
        audio_bytes = None
        mime_type = 'audio/webm'

        if audio_file:
            if audio_file.size > 10 * 1024 * 1024:
                return Response({
                    "ok": False,
                    "error": "Audio recording exceeded 10MB limit.",
                    "code": "AUDIO_TOO_LARGE"
                }, status=status.HTTP_400_BAD_REQUEST)
            try:
                audio_bytes = audio_file.read()
                mime_type = audio_file.content_type or 'audio/webm'
            except Exception as e:
                return Response({
                    "ok": False,
                    "error": "Failed to read audio file.",
                    "code": "AUDIO_READ_ERROR"
                }, status=status.HTTP_400_BAD_REQUEST)
        elif request.data.get('audioBase64'):
            b64_str = str(request.data.get('audioBase64'))
            if ',' in b64_str:
                header, b64_str = b64_str.split(',', 1)
                if 'data:' in header:
                    mime_type = header.split(';')[0].replace('data:', '')
            try:
                audio_bytes = base64.b64decode(b64_str)
                if len(audio_bytes) > 10 * 1024 * 1024:
                    return Response({
                        "ok": False,
                        "error": "Audio recording exceeded 10MB limit.",
                        "code": "AUDIO_TOO_LARGE"
                    }, status=status.HTTP_400_BAD_REQUEST)
            except Exception:
                return Response({
                    "ok": False,
                    "error": "Malformed base64 audio payload.",
                    "code": "INVALID_AUDIO_BASE64"
                }, status=status.HTTP_400_BAD_REQUEST)
        else:
            return Response({
                "ok": False,
                "error": "No audio file was received.",
                "code": "MISSING_AUDIO_FILE"
            }, status=status.HTTP_400_BAD_REQUEST)
        repo = str(request.data.get('repo', 'devsync-core'))[:64]
        branch = str(request.data.get('branch', 'main'))[:64]
        voice_name = str(request.data.get('voiceName', 'Puck'))
        conversation_id = request.data.get('conversationId')

        # Load or create conversation
        conv = _get_or_create_conversation(request.user, conversation_id=conversation_id, repo=repo, branch=branch)

        # Retrieve recent history for context continuity
        past_messages = list(conv.messages.order_by('created_at')[:8])
        history_list = []
        for m in past_messages:
            history_list.append({
                "role": "user" if m.role == 'user' else "mentor",
                "content": m.content
            })

        context_instruction = backend_voice_ai.build_system_instruction(
            user_profile={'username': request.user.username if request.user.is_authenticated else 'Developer'},
            active_repo=repo,
            active_branch=branch
        )

        # Process voice recording with Gemini
        result = backend_voice_ai.process_mentor_voice_recording(
            audio_bytes=audio_bytes,
            mime_type=mime_type,
            history=history_list,
            context_instruction=context_instruction,
            voice_name=voice_name
        )

        if not result.get('ok'):
            return Response(result, status=status.HTTP_400_BAD_REQUEST)

        transcription = result.get('transcription', 'Spoken question')
        reply = result.get('reply', 'DevSync AI Mentor processed your question.')
        audio_b64 = result.get('audioBase64', '')
        resp_mime = result.get('mimeType', 'audio/wav')

        # Persist messages in database
        try:
            AIMentorMessage.objects.create(
                conversation=conv,
                role='user',
                content=transcription
            )
            AIMentorMessage.objects.create(
                conversation=conv,
                role='mentor',
                content=reply,
                audio_base64=audio_b64 or ''
            )

            # Update conversation title
            if conv.title == 'New AI Mentor Session' or not conv.title:
                conv.title = transcription[:48] + ('...' if len(transcription) > 48 else '')
                conv.save(update_fields=['title', 'updated_at'])
        except Exception as e:
            logger.warning(f"Failed to persist mentor voice messages: {e}")

        return Response({
            "ok": True,
            "transcription": transcription,
            "reply": reply,
            "audioBase64": audio_b64,
            "mimeType": resp_mime,
            "conversationId": str(conv.id),
            "source": result.get('source', 'gemini')
        })


class AIMentorConversationsView(APIView):
    """
    Lists recent AI Mentor conversations or starts a new conversation.
    """
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        qs = AIMentorConversation.objects.all()
        if request.user.is_authenticated:
            qs = qs.filter(user=request.user)

        conversations = []
        for c in qs[:20]:
            conversations.append({
                "id": str(c.id),
                "title": c.title,
                "repo": c.repo,
                "branch": c.branch,
                "updatedAt": c.updated_at.isoformat() if c.updated_at else ''
            })

        return Response({"ok": True, "conversations": conversations})

    def post(self, request):
        repo = str(request.data.get('repo', 'devsync-core'))[:64]
        branch = str(request.data.get('branch', 'main'))[:64]
        title = str(request.data.get('title', 'New AI Mentor Session'))[:200]

        auth_user = request.user if request.user.is_authenticated else None
        conv = AIMentorConversation.objects.create(
            user=auth_user,
            repo=repo,
            branch=branch,
            title=title
        )
        return Response({
            "ok": True,
            "conversationId": str(conv.id),
            "title": conv.title
        }, status=status.HTTP_201_CREATED)


class AIMentorConversationDetailView(APIView):
    """
    Retrieves full message history of an AI Mentor conversation with ownership validation.
    """
    permission_classes = [permissions.AllowAny]

    def get(self, request, conversation_id):
        try:
            conv = AIMentorConversation.objects.get(id=conversation_id)
        except (AIMentorConversation.DoesNotExist, ValueError):
            return Response({"ok": False, "error": "Conversation not found."}, status=status.HTTP_404_NOT_FOUND)

        if request.user.is_authenticated and conv.user and conv.user != request.user:
            return Response({"ok": False, "error": "Unauthorized access to this conversation."}, status=status.HTTP_403_FORBIDDEN)

        messages = []
        for m in conv.messages.order_by('created_at'):
            messages.append({
                "id": str(m.id),
                "role": m.role,
                "content": m.content,
                "audioBase64": m.audio_base64 if m.audio_base64 else None,
                "createdAt": m.created_at.isoformat() if m.created_at else ''
            })

        return Response({
            "ok": True,
            "conversation": {
                "id": str(conv.id),
                "title": conv.title,
                "repo": conv.repo,
                "branch": conv.branch,
                "messages": messages
            }
        })


class VoiceTokenView(APIView):
    """Preserved endpoint for Gemini Live WebSocket ephemeral token."""
    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [VoiceAIRateThrottle]

    def get(self, request):
        return self._generate_token()

    def post(self, request):
        return self._generate_token()

    def _generate_token(self):
        gemini_key = getattr(settings, 'GEMINI_API_KEY', None)
        if gemini_key == '':
            return Response({'error': 'Gemini API key is not configured.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        if gemini_key is None:
            gemini_key = os.environ.get('GEMINI_API_KEY', '')
            if not gemini_key:
                return Response({'error': 'Gemini API key is not configured.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        token_res = backend_voice_ai.create_live_ephemeral_token()
        model_name = getattr(settings, 'GEMINI_LIVE_MODEL', getattr(settings, 'GEMINI_MODEL', 'gemini-2.0-flash-exp'))
        token_res['model'] = model_name
        return Response(token_res)


class VoiceContextView(APIView):
    """Preserved endpoint for grounded workspace context."""
    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [VoiceAIRateThrottle]

    def get(self, request):
        repo_raw = request.query_params.get('repo', 'devsync-core').strip()[:64]
        branch_raw = request.query_params.get('branch', 'main').strip()[:64]

        safe_repo = html.escape(repo_raw)
        safe_branch = html.escape(branch_raw)

        repo_objs = list(Repository.objects.all()[:6])
        pr_objs = list(PullRequest.objects.all()[:6])
        repos_data = [{'id': r.id, 'name': html.escape(r.name), 'description': html.escape(getattr(r, 'description', '') or '')} for r in repo_objs]
        prs_data = [{'id': p.id, 'title': html.escape(p.title), 'status': getattr(p, 'status', 'Open')} for p in pr_objs]

        system_instruction = backend_voice_ai.build_system_instruction(
            user_profile={'username': request.user.username if request.user.is_authenticated else 'Developer'},
            active_repo=safe_repo,
            active_branch=safe_branch,
            repos=repos_data,
            prs=prs_data
        )

        return Response({
            "ok": True,
            "activeRepo": safe_repo,
            "activeBranch": safe_branch,
            "systemInstruction": system_instruction
        })


class AIChatView(APIView):
    """Backwards-compatible AIChatView delegating to AIMentorChatView."""
    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [VoiceAIRateThrottle]

    def post(self, request):
        chat_view = AIMentorChatView()
        return chat_view.post(request)


class VoiceSynthesizeView(APIView):
    """Speech synthesis endpoint."""
    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [VoiceAIRateThrottle]

    def post(self, request):
        text = request.data.get('text', 'DevSync pairing active.')
        voice_name = request.data.get('voiceName', 'Puck')
        synth = backend_voice_ai.synthesize_speech(text, voice_name=voice_name)
        return Response({
            "ok": True,
            "audioBase64": synth.get('audioBase64', ''),
            "sampleRate": synth.get('sampleRate', 24000),
            "mimeType": synth.get('mimeType', 'audio/wav'),
            "voice": voice_name
        })


def voice_assistant_page(request):
    """Serves the voice assistant HTML page."""
    from devsync.views import page_assistant
    return page_assistant(request)
