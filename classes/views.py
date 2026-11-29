import logging

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from zoneinfo import ZoneInfo
from . import conf
from .broadcast import clear_class_whiteboard, publish_to_class, publish_to_user
from .models import ClassAttachment, ClassEnrollment, ClassMessage, ClassReaction, HandRaise, OnlineClass, TeacherArchivedFile, TeacherArchiveFolder
from .serializers import (
    ClassAttachmentSerializer,
    TeacherArchivedFileSerializer,
    TeacherArchiveFolderSerializer,
    ClassEnrollmentSerializer,
    ClassMessageSerializer,
    ClassReactionSerializer,
    HandRaiseSerializer,
    OnlineClassSerializer,
    UserBasicSerializer,
    NextOnlineClassSerializer
)
from django.db.models import F
from .signals import (
    attachment_deleted,
    attachment_uploaded,
    class_cancelled,
    class_created,
    class_ended,
    class_started,
    hand_acknowledged,
    hand_lowered,
    hand_raised,
    message_deleted,
    message_sent,
    mic_granted,
    mic_revoked,
    reaction_sent,
    student_enrolled,
    student_joined,
    student_kicked,
    student_left,
    student_spotlighted,
)
from .tokens import (
    generate_centrifugo_connection_token,
    generate_rtc_token,
    generate_whiteboard_subscription_token,
)
from .utils import is_teacher


User = get_user_model()
logger = logging.getLogger(__name__)


class OnlineClassViewSet(viewsets.ModelViewSet):
    serializer_class = OnlineClassSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        queryset = (
            OnlineClass.objects
            .select_related(
                'teacher',
                'booking',
                'placement_assessment__student',
                'placement_assessment__test',
            )
            .prefetch_related('enrollments')
        )
        if is_teacher(user):
            return queryset.filter(teacher=user)
        return queryset.filter(enrollments__student=user).distinct()

    def perform_create(self, serializer):
        teacher = serializer.validated_data.get('teacher') or self.request.user
        if not is_teacher(self.request.user) and teacher != self.request.user:
            raise PermissionDenied('Only teachers can create online classes.')
        if not is_teacher(teacher):
            raise PermissionDenied('Class owner must be a teacher.')

        with transaction.atomic():
            class_instance = serializer.save(teacher=teacher)
            assessment = class_instance.placement_assessment

            enrollment = None
            enrollment_created = False
            if assessment_id := class_instance.placement_assessment_id:
                enrollment, enrollment_created = ClassEnrollment.objects.update_or_create(
                    class_session=class_instance,
                    student=assessment.student,
                    defaults={
                        'can_unmute': False,
                        'can_share_video': False,
                        'can_share_screen': False,
                        'is_moderator': False,
                        'left_at': None,
                    },
                )

            def publish_creation_events():
                class_created.send(
                    sender=OnlineClass,
                    class_instance=class_instance,
                    created_by=self.request.user,
                )

                if enrollment and enrollment_created:
                    student_enrolled.send(
                        sender=ClassEnrollment,
                        class_instance=class_instance,
                        student=enrollment.student,
                    )
                    publish_to_user(
                        enrollment.student_id,
                        'class.enrolled',
                        {
                            'class_id': str(class_instance.id),
                            'source': 'placement_assessment',
                            'placement_assessment_id': assessment_id,
                        },
                    )

            transaction.on_commit(publish_creation_events)

    def _get_participant_context(self, class_instance):
        user = self.request.user
        teacher_participant = class_instance.teacher_id == user.id
        enrollment = None
        if not teacher_participant:
            enrollment = ClassEnrollment.objects.filter(
                class_session=class_instance,
                student=user,
                left_at__isnull=True,
            ).first()
        return teacher_participant, enrollment

    def _ensure_participant(self, class_instance):
        teacher_participant, enrollment = self._get_participant_context(class_instance)
        if not teacher_participant and enrollment is None:
            return None, None, Response({'error': 'Not enrolled'}, status=status.HTTP_403_FORBIDDEN)
        return teacher_participant, enrollment, None

    def _ensure_teacher(self, class_instance):
        if class_instance.teacher_id != self.request.user.id:
            return Response({'error': 'Only class teacher can perform this action'}, status=status.HTTP_403_FORBIDDEN)
        return None

    def _ensure_joinable(self, class_instance):
        if class_instance.status != OnlineClass.STATUS_ACTIVE:
            return Response({'error': 'Only active classes can be joined'}, status=status.HTTP_400_BAD_REQUEST)
        return None

    def _class_payload(self, class_instance):
        return {
            'id': str(class_instance.id),
            'title': class_instance.title,
            'description': class_instance.description,
            'teacher': UserBasicSerializer(class_instance.teacher).data,
            'status': class_instance.status,
            'sourceType': class_instance.source_type,
            'bookingId': class_instance.booking_id,
            'placementAssessmentId': class_instance.placement_assessment_id,
            'studentId': (
                class_instance.placement_assessment.student_id
                if class_instance.placement_assessment_id
                else None
            ),
            'settings': {
                'allowStudentChat': class_instance.allow_student_chat,
                'allowStudentReactions': class_instance.allow_student_reactions,
                'allowStudentVideo': True,
                'enableRecording': class_instance.enable_recording,
                'requireApprovalToJoin': class_instance.require_approval_to_join,
            },
            'scheduledStart': class_instance.scheduled_start.isoformat() if class_instance.scheduled_start else None,
            'scheduledEnd': class_instance.scheduled_end.isoformat() if class_instance.scheduled_end else None,
            'actualStart': class_instance.actual_start.isoformat() if class_instance.actual_start else None,
            'actualEnd': class_instance.actual_end.isoformat() if class_instance.actual_end else None,
            'roomId': str(class_instance.room_id),
            'enrolledCount': class_instance.enrolled_count,
            'maxStudents': class_instance.max_students,
        }

    def _message_payload(self, message):
        return {
            'id': str(message.id),
            'sender': UserBasicSerializer(message.sender).data,
            'content': message.content,
            'isPrivate': message.is_private,
            'recipient': UserBasicSerializer(message.recipient).data if message.recipient else None,
            'isDeleted': message.is_deleted,
            'deletedBy': UserBasicSerializer(message.deleted_by).data if message.deleted_by else None,
            'deletedAt': message.deleted_at.isoformat() if message.deleted_at else None,
            'createdAt': message.created_at.isoformat() if message.created_at else None,
        }

    def _attachment_payload(self, attachment, request):
        return {
            'id': str(attachment.id),
            'uploadedBy': UserBasicSerializer(attachment.uploaded_by).data,
            'fileUrl': request.build_absolute_uri(attachment.file.url),
            'fileName': attachment.original_filename,
            'title': (attachment.title or '').strip() or attachment.original_filename,
            'fileSize': attachment.file_size,
            'contentType': attachment.content_type,
            'archiveFileId': str(attachment.archive_file_id) if attachment.archive_file_id else None,
            'isPresented': attachment.is_presented,
            'isDeleted': attachment.is_deleted,
            'deletedBy': UserBasicSerializer(attachment.deleted_by).data if attachment.deleted_by else None,
            'deletedAt': attachment.deleted_at.isoformat() if attachment.deleted_at else None,
            'createdAt': attachment.created_at.isoformat() if attachment.created_at else None,
        }

    def _archive_folder_payload(self, folder):
        return {
            'id': str(folder.id),
            'title': folder.title,
            'createdAt': folder.created_at.isoformat() if folder.created_at else None,
        }

    def _archive_file_payload(self, archive_file, request):
        return {
            'id': str(archive_file.id),
            'fileUrl': request.build_absolute_uri(archive_file.file.url),
            'fileName': archive_file.original_filename,
            'title': archive_file.display_title,
            'fileSize': archive_file.file_size,
            'contentType': archive_file.content_type,
            'folderIds': [str(folder.id) for folder in archive_file.folders.all()],
            'folders': [self._archive_folder_payload(folder) for folder in archive_file.folders.all() if not folder.is_deleted],
            'createdAt': archive_file.created_at.isoformat() if archive_file.created_at else None,
        }

    def _publish_attachment_presentation(self, class_instance, payload):
        # Publish on the class stream and also directly to every enrolled student.
        # The direct user publication makes presentation changes resilient if a
        # class-channel publication is missed while a mobile app is resuming.
        publish_to_class(str(class_instance.id), 'attachment.presentation_changed', payload)
        student_ids = class_instance.enrollments.filter(left_at__isnull=True).values_list('student_id', flat=True)
        for student_id in student_ids:
            publish_to_user(student_id, 'attachment.presentation_changed', payload)

    def _hand_payload(self, hand):
        return {
            'id': str(hand.id),
            'student': UserBasicSerializer(hand.student).data,
            'raisedAt': hand.raised_at.isoformat() if hand.raised_at else None,
            'loweredAt': hand.lowered_at.isoformat() if hand.lowered_at else None,
            'acknowledgedBy': UserBasicSerializer(hand.acknowledged_by).data if hand.acknowledged_by else None,
            'acknowledgedAt': hand.acknowledged_at.isoformat() if hand.acknowledged_at else None,
            'isActive': hand.lowered_at is None,
            'isAcknowledged': hand.acknowledged_at is not None,
            'durationSeconds': hand.duration_seconds,
        }

    def _participant_payload(self, user, role, enrollment=None, class_instance=None):
        if class_instance is None and enrollment is not None:
            class_instance = enrollment.class_session
        return {
            'id': str(user.id),
            'user': UserBasicSerializer(user).data,
            'role': role,
            'isHandRaised': HandRaise.objects.filter(
                class_session=class_instance,
                student=user,
                lowered_at__isnull=True,
            ).exists() if class_instance else False,
            'isMuted': True,
            'isVideoOn': False,
            'isScreenSharing': False,
            'isSpotlighted': False,
            'canUnmute': True if role == 'teacher' else bool(enrollment and enrollment.can_unmute),
            'canShareVideo': True if role == 'teacher' else bool(enrollment and enrollment.can_share_video),
            'canShareScreen': True if role == 'teacher' else bool(enrollment and enrollment.can_share_screen),
            'canDrawOnWhiteboard': role == 'teacher',
        }

    def _participants(self, class_instance):
        participants = [
            self._participant_payload(class_instance.teacher, 'teacher', class_instance=class_instance),
        ]
        enrollments = class_instance.enrollments.select_related('student').filter(left_at__isnull=True)
        for enrollment in enrollments:
            participants.append(self._participant_payload(enrollment.student, 'student', enrollment, class_instance))
        return participants

    @action(detail=False, methods=['post'], url_path='reset')
    def reset_sessions(self, request):
        ClassEnrollment.objects.update(joined_at=None, left_at=None)
        HandRaise.objects.all().delete()
        return Response({'ok': True, 'message': 'All sessions cleared'})

    @action(detail=True, methods=['post'])
    def start(self, request, pk=None):
        class_instance = self.get_object()
        teacher_error = self._ensure_teacher(class_instance)
        if teacher_error:
            return teacher_error
        try:
            class_instance.start()
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        data = OnlineClassSerializer(class_instance, context={'request': request}).data
        publish_to_class(str(class_instance.id), 'class.started', self._class_payload(class_instance))
        class_started.send(sender=OnlineClass, class_instance=class_instance)
        return Response(data)

    @action(detail=True, methods=['post'])
    def end(self, request, pk=None):
        class_instance = self.get_object()

        teacher_error = self._ensure_teacher(class_instance)
        if teacher_error:
            return teacher_error

        try:
            class_instance.end()
        except ValueError as exc:
            return Response(
                {'error': str(exc)},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Attendance and score rewards belong to booking-based classes only.
        # Placement-based classes have no ClassBooking, so they must not create
        # Attendance rows with a null booking.
        if class_instance.booking_id and not class_instance.reward_granted:
            from classroom.models import Attendance

            enrollments = ClassEnrollment.objects.select_related('student').filter(
                class_session=class_instance
            )

            present_student_ids = []

            for enrollment in enrollments:
                attendance, created = Attendance.objects.get_or_create(
                    booking=class_instance.booking,
                    student=enrollment.student,
                    defaults={'status': 'absent'}
                )

                if attendance.status == 'present':
                    present_student_ids.append(enrollment.student_id)

            if present_student_ids:
                User.objects.filter(
                    id__in=present_student_ids
                ).update(
                    student_score=F('student_score') + 20
                )

            class_instance.reward_granted = True
            class_instance.save(update_fields=['reward_granted'])

        data = OnlineClassSerializer(
            class_instance,
            context={'request': request}
        ).data

        publish_to_class(
            str(class_instance.id),
            'class.ended',
            self._class_payload(class_instance)
        )

        class_ended.send(
            sender=OnlineClass,
            class_instance=class_instance,
            duration_minutes=class_instance.actual_duration_minutes
        )

        return Response(data)
    

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        class_instance = self.get_object()
        teacher_error = self._ensure_teacher(class_instance)
        if teacher_error:
            return teacher_error
        try:
            class_instance.cancel()
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        data = OnlineClassSerializer(class_instance, context={'request': request}).data
        publish_to_class(str(class_instance.id), 'class.cancelled', self._class_payload(class_instance))
        class_cancelled.send(sender=OnlineClass, class_instance=class_instance, cancelled_by=request.user)
        return Response(data)

    @action(detail=True, methods=['get'])
    def participants(self, request, pk=None):
        class_instance = self.get_object()
        _, _, error = self._ensure_participant(class_instance)
        if error:
            return error
        return Response({'results': self._participants(class_instance)})

    @action(detail=True, methods=['get'])
    def enrollments(self, request, pk=None):
        class_instance = self.get_object()
        teacher_error = self._ensure_teacher(class_instance)
        if teacher_error:
            return teacher_error
        enrollments = class_instance.enrollments.select_related('student').all()
        return Response({'results': ClassEnrollmentSerializer(enrollments, many=True).data})

    @action(detail=True, methods=['post'])
    def enroll(self, request, pk=None):
        class_instance = self.get_object()
        teacher_error = self._ensure_teacher(class_instance)
        if teacher_error:
            return teacher_error

        serializer = ClassEnrollmentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        student = serializer.validated_data.get('student')
        if not student:
            return Response({'student_id': 'This field is required.'}, status=status.HTTP_400_BAD_REQUEST)
        if class_instance.is_full:
            return Response({'error': 'Class is full'}, status=status.HTTP_400_BAD_REQUEST)

        enrollment, created = ClassEnrollment.objects.update_or_create(
            class_session=class_instance,
            student=student,
            defaults={
                'can_unmute': serializer.validated_data.get('can_unmute', False),
                'can_share_video': serializer.validated_data.get('can_share_video', False),
                'can_share_screen': serializer.validated_data.get('can_share_screen', False),
                'is_moderator': serializer.validated_data.get('is_moderator', False),
                'left_at': None,
            },
        )
        response_status = status.HTTP_201_CREATED if created else status.HTTP_200_OK
        student_enrolled.send(sender=ClassEnrollment, class_instance=class_instance, student=student)
        publish_to_user(student.id, 'class.enrolled', {'class_id': str(class_instance.id)})
        return Response(ClassEnrollmentSerializer(enrollment).data, status=response_status)

    @action(detail=True, methods=['post'])
    def join(self, request, pk=None):
        class_instance = self.get_object()
        user = request.user
        
        # Check if teacher
        teacher_participant = class_instance.teacher_id == user.id
        enrollment = None
        
        if not teacher_participant:
            # Look for any enrollment (including previously left ones) to allow rejoin
            enrollment = ClassEnrollment.objects.filter(
                class_session=class_instance,
                student=user,
            ).first()
            
            if enrollment and enrollment.left_at is not None:
                # Re-activate the enrollment (allow rejoin)
                enrollment.left_at = None
                enrollment.save(update_fields=['left_at'])
            
            if not enrollment:
                return Response({'error': 'Not enrolled'}, status=status.HTTP_403_FORBIDDEN)
        
        joinable_error = self._ensure_joinable(class_instance)
        if joinable_error:
            return joinable_error

        role = 'teacher' if teacher_participant else 'student'
        if enrollment:
            enrollment.join()

            # Attendance is tied to ClassBooking and must only be created for
            # booking-based classes. Placement classes have booking=None.
            if not teacher_participant and class_instance.booking_id:
                from classroom.models import Attendance

                Attendance.objects.get_or_create(
                    booking=class_instance.booking,
                    student=user,
                    defaults={'status': 'present'},
                )

        publish_to_class(
            str(class_instance.id),
            'participant.joined',
            self._participant_payload(user, role, enrollment, class_instance=class_instance),
        )
        student_joined.send(sender=ClassEnrollment, class_instance=class_instance, student=user)
        return self._connection_payload(class_instance, user, teacher_participant, enrollment)

    @action(detail=True, methods=['post'], url_path='connection-refresh')
    def connection_refresh(self, request, pk=None):
        """Refresh active classroom credentials without joining again or broadcasting presence."""
        class_instance = self.get_object()
        if class_instance.status != OnlineClass.STATUS_ACTIVE:
            return Response({'code': 'class_inactive', 'error': 'Class is no longer active'}, status=status.HTTP_409_CONFLICT)
        teacher_participant, enrollment, error = self._ensure_participant(class_instance)
        if error:
            return Response({'code': 'class_access_revoked', 'error': 'Class access is no longer active'}, status=status.HTTP_403_FORBIDDEN)
        return self._connection_payload(class_instance, request.user, teacher_participant, enrollment)

    def _connection_payload(self, class_instance, user, teacher_participant, enrollment):
        if teacher_participant:
            permissions = {
                'consume': True,
                'produceAudio': True,
                'produceVideo': True,
                'produceScreen': True,
                'manageRecording': True,
            }
            can_draw = True
        else:
            permissions = {
                'consume': True,
                'produceAudio': enrollment.can_unmute,
                'produceVideo': enrollment.can_share_video,
                'produceScreen': enrollment.can_share_screen,
                'manageRecording': False,
            }
            can_draw = False

        participants = self._participants(class_instance)

        return Response({
            'class': self._class_payload(class_instance),
            'rtc': {
                'token': generate_rtc_token(
                    user.id,
                    class_instance.room_id,
                    permissions,
                    call_id=class_instance.id,
                    session_id=f'{class_instance.id}:{user.id}',
                    call_type='classroom',
                ),
                'wsUrl': conf.RTC_WS_URL,
                'roomId': str(class_instance.room_id),
                'iceServers': conf.RTC_ICE_SERVERS,
                'permissions': permissions,
            },
            'realtime': {
                'token': generate_centrifugo_connection_token(user.id),
                'wsUrl': conf.CENTRIFUGO_WS_URL,
                'channels': [
                    f'class:{class_instance.id}',
                    f'user:{user.id}',
                    *([f'class:{class_instance.id}:control'] if teacher_participant else []),
                ],
            },
            'whiteboard': {
                'subscriptionToken': generate_whiteboard_subscription_token(user.id, str(class_instance.id), can_draw),
                'channel': f'whiteboard:class:{class_instance.id}',
                'canDraw': can_draw,
            },
            'user': UserBasicSerializer(user).data,
            'participants': participants,
        })

    @action(detail=True, methods=['post'])
    def leave(self, request, pk=None):
        class_instance = self.get_object()
        _, enrollment, error = self._ensure_participant(class_instance)
        if error:
            return error
        if enrollment:
            enrollment.leave()
        publish_to_class(str(class_instance.id), 'participant.left', {'user_id': str(request.user.id)})
        student_left.send(sender=ClassEnrollment, class_instance=class_instance, student=request.user)
        return Response({'ok': True})

    @action(detail=True, methods=['get', 'post'], url_path='messages')
    def messages(self, request, pk=None):
        class_instance = self.get_object()
        is_teacher_user, _, error = self._ensure_participant(class_instance)
        if error:
            return error

        if request.method == 'GET':
            limit = int(request.query_params.get('limit', conf.MESSAGE_HISTORY_LIMIT))
            limit = max(1, min(limit, conf.MESSAGE_HISTORY_LIMIT))
            messages = class_instance.messages.select_related('sender', 'recipient', 'deleted_by').filter(
                is_deleted=False,
            ).filter(
                Q(is_private=False)
                | Q(sender=request.user)
                | Q(recipient=request.user)
                | Q(class_session__teacher=request.user)
            ).order_by('-created_at')[:limit]
            return Response({'results': [self._message_payload(message) for message in reversed(list(messages))]})

        if not is_teacher_user and not class_instance.allow_student_chat:
            return Response({'error': 'Student chat is disabled'}, status=status.HTTP_403_FORBIDDEN)

        serializer = ClassMessageSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        content = serializer.validated_data.get('content', '').strip()
        if not content:
            raise ValidationError({'content': 'This field is required.'})

        recipient = serializer.validated_data.get('recipient')
        is_private = serializer.validated_data.get('is_private', False)
        if recipient and recipient == request.user:
            raise ValidationError({'recipient_id': 'Recipient must be another user.'})
        if is_private and recipient:
            allowed_user_ids = {class_instance.teacher_id}
            allowed_user_ids.update(class_instance.enrollments.filter(left_at__isnull=True).values_list('student_id', flat=True))
            if recipient.id not in allowed_user_ids:
                raise ValidationError({'recipient_id': 'Recipient must be a class participant.'})

        message = ClassMessage.objects.create(
            class_session=class_instance,
            sender=request.user,
            content=content,
            is_private=is_private,
            recipient=recipient,
        )
        message_data = self._message_payload(message)
        publish_to_class(str(class_instance.id), 'chat.message', message_data)
        message_sent.send(sender=ClassMessage, class_instance=class_instance, message=message)
        return Response(message_data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['delete'], url_path='messages/(?P<message_id>[^/.]+)')
    def delete_message(self, request, pk=None, message_id=None):
        class_instance = self.get_object()
        message = ClassMessage.objects.filter(class_session=class_instance, pk=message_id).first()
        if not message:
            return Response({'error': 'Message not found'}, status=status.HTTP_404_NOT_FOUND)
        if message.sender_id != request.user.id and class_instance.teacher_id != request.user.id:
            return Response({'error': 'Permission denied'}, status=status.HTTP_403_FORBIDDEN)
        message.soft_delete(request.user)
        publish_to_class(str(class_instance.id), 'chat.deleted', {'message_id': str(message.id)})
        message_deleted.send(sender=ClassMessage, class_instance=class_instance, message=message, deleted_by=request.user)
        return Response({'ok': True})

    @action(detail=False, methods=['get', 'post'], url_path='teacher-archive')
    def teacher_archive(self, request):
        if not is_teacher(request.user):
            return Response({'error': 'Only teachers can access the file archive'}, status=status.HTTP_403_FORBIDDEN)

        if request.method == 'GET':
            files = TeacherArchivedFile.objects.prefetch_related('folders').filter(
                teacher=request.user,
                is_deleted=False,
            )
            folder_id = request.query_params.get('folder_id')
            if folder_id and str(folder_id).lower() not in {'none', 'null', 'unfiled'}:
                files = files.filter(folders__id=folder_id, folders__teacher=request.user, folders__is_deleted=False).distinct()
            files = files.order_by('-created_at')
            folders = TeacherArchiveFolder.objects.filter(teacher=request.user, is_deleted=False).order_by('title', 'created_at')
            return Response({
                'results': [self._archive_file_payload(item, request) for item in files],
                'folders': [self._archive_folder_payload(folder) for folder in folders],
            })

        serializer = TeacherArchivedFileSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        uploaded_file = serializer.validated_data['file']
        if uploaded_file.size > conf.ATTACHMENT_MAX_SIZE_BYTES:
            raise ValidationError({'file': f'File exceeds the maximum size of {conf.ATTACHMENT_MAX_SIZE_BYTES // (1024 * 1024)}MB.'})

        title = (serializer.validated_data.get('title') or '').strip() or uploaded_file.name
        folders = serializer.validated_data.get('folders', [])
        archive_file = TeacherArchivedFile.objects.create(
            teacher=request.user,
            
            title=title,
            file=uploaded_file,
            original_filename=uploaded_file.name,
            file_size=uploaded_file.size,
            content_type=getattr(uploaded_file, 'content_type', '') or '',
        )
        if folders:
            archive_file.folders.set(folders)
        return Response(self._archive_file_payload(archive_file, request), status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['patch', 'delete'], url_path=r'teacher-archive/files/(?P<archive_id>[^/.]+)')
    def teacher_archive_file_detail(self, request, archive_id=None):
        if not is_teacher(request.user):
            return Response({'error': 'Only teachers can manage the file archive'}, status=status.HTTP_403_FORBIDDEN)
        archive_file = TeacherArchivedFile.objects.prefetch_related('folders').filter(
            pk=archive_id,
            teacher=request.user,
            is_deleted=False,
        ).first()
        if not archive_file:
            return Response({'error': 'Archived file not found'}, status=status.HTTP_404_NOT_FOUND)

        if request.method == 'DELETE':
            archive_file.soft_delete()
            return Response({'ok': True})

        update_fields = []
        if 'title' in request.data:
            title = str(request.data.get('title') or '').strip()
            if not title:
                raise ValidationError({'title': 'Title cannot be empty.'})
            archive_file.title = title[:255]
            update_fields.append('title')

        if 'folder_ids' in request.data or 'folderIds' in request.data:
            raw_folder_ids = request.data.get('folder_ids', request.data.get('folderIds')) or []

            if isinstance(raw_folder_ids, str):
                raw_folder_ids = [raw_folder_ids]

            folders = list(
                TeacherArchiveFolder.objects.filter(
                    pk__in=raw_folder_ids,
                    teacher=request.user,
                    is_deleted=False,
                )
            )

            if len(folders) != len(raw_folder_ids):
                raise ValidationError({'folder_ids': 'One or more folders not found.'})

            archive_file.folders.set(folders)

        if update_fields:
            update_fields.append('updated_at')
            archive_file.save(update_fields=update_fields)
        return Response(self._archive_file_payload(archive_file, request))

    @action(detail=False, methods=['get', 'post'], url_path='teacher-archive/folders')
    def teacher_archive_folders(self, request):
        if not is_teacher(request.user):
            return Response({'error': 'Only teachers can manage archive folders'}, status=status.HTTP_403_FORBIDDEN)

        if request.method == 'GET':
            folders = TeacherArchiveFolder.objects.filter(teacher=request.user, is_deleted=False).order_by('title', 'created_at')
            return Response({'results': [self._archive_folder_payload(folder) for folder in folders]})

        title = str(request.data.get('title') or '').strip()
        if not title:
            raise ValidationError({'title': 'This field is required.'})
        if TeacherArchiveFolder.objects.filter(teacher=request.user, is_deleted=False, title__iexact=title).exists():
            raise ValidationError({'title': 'A folder with this title already exists.'})
        folder = TeacherArchiveFolder.objects.create(teacher=request.user, title=title[:120])
        return Response(self._archive_folder_payload(folder), status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['patch', 'delete'], url_path=r'teacher-archive/folders/(?P<folder_id>[^/.]+)')
    def teacher_archive_folder_detail(self, request, folder_id=None):
        if not is_teacher(request.user):
            return Response({'error': 'Only teachers can manage archive folders'}, status=status.HTTP_403_FORBIDDEN)
        folder = TeacherArchiveFolder.objects.filter(pk=folder_id, teacher=request.user, is_deleted=False).first()
        if not folder:
            return Response({'error': 'Folder not found'}, status=status.HTTP_404_NOT_FOUND)

        if request.method == 'DELETE':
            folder.soft_delete()
            return Response({'ok': True})

        title = str(request.data.get('title') or '').strip()
        if not title:
            raise ValidationError({'title': 'This field is required.'})
        if TeacherArchiveFolder.objects.filter(teacher=request.user, is_deleted=False, title__iexact=title).exclude(pk=folder.pk).exists():
            raise ValidationError({'title': 'A folder with this title already exists.'})
        folder.title = title[:120]
        folder.save(update_fields=['title', 'updated_at'])
        return Response(self._archive_folder_payload(folder))

    @action(detail=True, methods=['post'], url_path='attachments/from-archive')
    def attachment_from_archive(self, request, pk=None):
        class_instance = self.get_object()
        if class_instance.teacher_id != request.user.id:
            return Response({'error': 'Only the class teacher can add attachments'}, status=status.HTTP_403_FORBIDDEN)

        archive_id = request.data.get('archive_id') or request.data.get('archiveId')
        if not archive_id:
            raise ValidationError({'archive_id': 'This field is required.'})
        archive_file = TeacherArchivedFile.objects.filter(
            pk=archive_id,
            teacher=request.user,
            is_deleted=False,
        ).first()
        if not archive_file:
            return Response({'error': 'Archived file not found'}, status=status.HTTP_404_NOT_FOUND)

        attachment = ClassAttachment.objects.create(
            class_session=class_instance,
            uploaded_by=request.user,
            file=archive_file.file.name,
            original_filename=archive_file.original_filename,
            title=archive_file.display_title,
            file_size=archive_file.file_size,
            content_type=archive_file.content_type,
            archive_file=archive_file,
        )
        attachment_data = self._attachment_payload(attachment, request)
        publish_to_class(str(class_instance.id), 'attachment.added', attachment_data)
        attachment_uploaded.send(sender=ClassAttachment, class_instance=class_instance, attachment=attachment)
        return Response(attachment_data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path=r'attachments/(?P<attachment_id>[^/.]+)/present')
    def present_attachment(self, request, pk=None, attachment_id=None):
        class_instance = self.get_object()
        if class_instance.teacher_id != request.user.id:
            return Response({'error': 'Only the class teacher can control attachment presentation'}, status=status.HTTP_403_FORBIDDEN)
        attachment = ClassAttachment.objects.filter(
            class_session=class_instance,
            pk=attachment_id,
            is_deleted=False,
        ).first()
        if not attachment:
            return Response({'error': 'Attachment not found'}, status=status.HTTP_404_NOT_FOUND)

        with transaction.atomic():
            class_instance.attachments.filter(is_presented=True).exclude(pk=attachment.pk).update(is_presented=False)
            if not attachment.is_presented:
                attachment.is_presented = True
                attachment.save(update_fields=['is_presented', 'updated_at'])

        attachment_data = self._attachment_payload(attachment, request)
        self._publish_attachment_presentation(class_instance, {
            'attachment_id': str(attachment.id),
            'attachment': attachment_data,
        })
        return Response(attachment_data)

    @action(detail=True, methods=['post'], url_path='attachments/presentation/close')
    def close_attachment_presentation(self, request, pk=None):
        class_instance = self.get_object()
        if class_instance.teacher_id != request.user.id:
            return Response({'error': 'Only the class teacher can control attachment presentation'}, status=status.HTTP_403_FORBIDDEN)
        class_instance.attachments.filter(is_presented=True).update(is_presented=False)
        self._publish_attachment_presentation(class_instance, {'attachment_id': None})
        return Response({'ok': True, 'attachment_id': None})

    @action(detail=True, methods=['get', 'post'], url_path='attachments')
    def attachments(self, request, pk=None):
        class_instance = self.get_object()
        is_teacher_user, _, error = self._ensure_participant(class_instance)
        if error:
            return error

        if request.method == 'GET':
            attachments = class_instance.attachments.select_related('uploaded_by', 'deleted_by', 'archive_file').filter(
                is_deleted=False,
            ).order_by('created_at')
            return Response({'results': [self._attachment_payload(attachment, request) for attachment in attachments]})

        if not is_teacher_user:
            return Response({'error': 'Only the class teacher can upload attachments'}, status=status.HTTP_403_FORBIDDEN)

        serializer = ClassAttachmentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        uploaded_file = serializer.validated_data['file']
        if uploaded_file.size > conf.ATTACHMENT_MAX_SIZE_BYTES:
            raise ValidationError({'file': f'File exceeds the maximum size of {conf.ATTACHMENT_MAX_SIZE_BYTES // (1024 * 1024)}MB.'})

        attachment = ClassAttachment.objects.create(
            class_session=class_instance,
            uploaded_by=request.user,
            file=uploaded_file,
            original_filename=uploaded_file.name,
            title=uploaded_file.name,
            file_size=uploaded_file.size,
            content_type=getattr(uploaded_file, 'content_type', '') or '',
        )
        attachment_data = self._attachment_payload(attachment, request)
        publish_to_class(str(class_instance.id), 'attachment.added', attachment_data)
        attachment_uploaded.send(sender=ClassAttachment, class_instance=class_instance, attachment=attachment)
        return Response(attachment_data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['delete'], url_path='attachments/(?P<attachment_id>[^/.]+)')
    def delete_attachment(self, request, pk=None, attachment_id=None):
        class_instance = self.get_object()
        attachment = ClassAttachment.objects.filter(class_session=class_instance, pk=attachment_id).first()
        if not attachment:
            return Response({'error': 'Attachment not found'}, status=status.HTTP_404_NOT_FOUND)
        if class_instance.teacher_id != request.user.id:
            return Response({'error': 'Only the class teacher can delete attachments'}, status=status.HTTP_403_FORBIDDEN)
        was_presented = attachment.is_presented
        attachment.is_presented = False
        attachment.soft_delete(request.user)
        if was_presented:
            self._publish_attachment_presentation(class_instance, {'attachment_id': None})
        publish_to_class(str(class_instance.id), 'attachment.deleted', {'attachment_id': str(attachment.id)})
        attachment_deleted.send(sender=ClassAttachment, class_instance=class_instance, attachment=attachment, deleted_by=request.user)
        return Response({'ok': True})

    @action(detail=True, methods=['post'], url_path='hand/raise')
    def raise_hand(self, request, pk=None):
        class_instance = self.get_object()
        is_teacher_user, _, error = self._ensure_participant(class_instance)
        if error:
            return error
        if is_teacher_user:
            return Response({'error': 'Teacher cannot raise hand'}, status=status.HTTP_400_BAD_REQUEST)

        hand = HandRaise.objects.filter(class_session=class_instance, student=request.user, lowered_at__isnull=True).first()
        if hand is None:
            hand = HandRaise.objects.create(class_session=class_instance, student=request.user)
        hand_data = self._hand_payload(hand)
        publish_to_class(str(class_instance.id), 'hand.raised', hand_data)
        hand_raised.send(sender=HandRaise, class_instance=class_instance, student=request.user, hand_raise=hand)
        return Response(hand_data)

    @action(detail=True, methods=['post'], url_path='hand/lower')
    def lower_hand(self, request, pk=None):
        class_instance = self.get_object()
        _, _, error = self._ensure_participant(class_instance)
        if error:
            return error
        HandRaise.objects.filter(class_session=class_instance, student=request.user, lowered_at__isnull=True).update(lowered_at=timezone.now())
        publish_to_class(str(class_instance.id), 'hand.lowered', {'user_id': str(request.user.id)})
        hand_lowered.send(sender=HandRaise, class_instance=class_instance, student=request.user, hand_raise=None)
        return Response({'ok': True})

    @action(detail=True, methods=['post'], url_path='hands/(?P<user_id>[^/.]+)/acknowledge')
    def acknowledge_hand(self, request, pk=None, user_id=None):
        class_instance = self.get_object()
        teacher_error = self._ensure_teacher(class_instance)
        if teacher_error:
            return teacher_error
        hand = HandRaise.objects.filter(class_session=class_instance, student_id=user_id, lowered_at__isnull=True).first()
        if not hand:
            return Response({'error': 'Active hand raise not found'}, status=status.HTTP_404_NOT_FOUND)
        hand.acknowledge(request.user)
        # Acknowledging is the teacher's dismiss action, so close the active
        # request instead of leaving it in the hand queue.
        hand.lowered_at = timezone.now()
        hand.save(update_fields=['lowered_at'])
        publish_to_class(str(class_instance.id), 'hand.acknowledged', {
            'user_id': str(user_id),
            'acknowledged_by': UserBasicSerializer(request.user).data,
        })
        hand_acknowledged.send(sender=HandRaise, class_instance=class_instance, student=hand.student, hand_raise=hand, acknowledged_by=request.user)
        return Response(self._hand_payload(hand))

    @action(detail=True, methods=['get'], url_path='hands')
    def hand_queue(self, request, pk=None):
        class_instance = self.get_object()
        _, _, error = self._ensure_participant(class_instance)
        if error:
            return error
        hands = HandRaise.objects.select_related('student', 'acknowledged_by').filter(class_session=class_instance, lowered_at__isnull=True)
        return Response({'results': [self._hand_payload(hand) for hand in hands]})

    @action(detail=True, methods=['post'], url_path='reactions')
    def send_reaction(self, request, pk=None):
        class_instance = self.get_object()
        is_teacher_user, _, error = self._ensure_participant(class_instance)
        if error:
            return error
        if not is_teacher_user and not class_instance.allow_student_reactions:
            return Response({'error': 'Student reactions are disabled'}, status=status.HTTP_403_FORBIDDEN)
        if conf.REACTION_RATE_LIMIT:
            recent_reactions = ClassReaction.objects.filter(
                class_session=class_instance,
                student=request.user,
                created_at__gte=timezone.now() - timezone.timedelta(minutes=1),
            ).count()
            if recent_reactions >= conf.REACTION_RATE_LIMIT:
                return Response({'error': 'Reaction rate limit exceeded'}, status=status.HTTP_429_TOO_MANY_REQUESTS)
        serializer = ClassReactionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        reaction = ClassReaction.objects.create(
            class_session=class_instance,
            student=request.user,
            emoji=serializer.validated_data['emoji'],
            message=serializer.validated_data.get('message'),
        )
        reaction_data = {
            'user': UserBasicSerializer(request.user).data,
            'emoji': reaction.emoji,
            'timestamp': reaction.created_at.isoformat() if reaction.created_at else None,
        }
        publish_to_class(str(class_instance.id), 'reaction.added', reaction_data)
        reaction_sent.send(sender=ClassReaction, class_instance=class_instance, reaction=reaction)
        return Response({'ok': True})

    @action(detail=True, methods=['post'], url_path='grant-mic/(?P<user_id>[^/.]+)')
    def grant_mic(self, request, pk=None, user_id=None):
        return self._update_student_permission(pk, user_id, 'can_unmute', True, 'mic.granted', 'canUnmute')

    @action(detail=True, methods=['post'], url_path='revoke-mic/(?P<user_id>[^/.]+)')
    def revoke_mic(self, request, pk=None, user_id=None):
        return self._update_student_permission(pk, user_id, 'can_unmute', False, 'mic.revoked', 'canUnmute')

    @action(detail=True, methods=['post'], url_path='grant-camera/(?P<user_id>[^/.]+)')
    def grant_camera(self, request, pk=None, user_id=None):
        return self._update_student_permission(pk, user_id, 'can_share_video', True, 'camera.granted', 'canShareVideo')

    @action(detail=True, methods=['post'], url_path='revoke-camera/(?P<user_id>[^/.]+)')
    def revoke_camera(self, request, pk=None, user_id=None):
        return self._update_student_permission(pk, user_id, 'can_share_video', False, 'camera.revoked', 'canShareVideo')

    @action(detail=True, methods=['post'], url_path='grant-screen/(?P<user_id>[^/.]+)')
    def grant_screen(self, request, pk=None, user_id=None):
        return self._update_student_permission(pk, user_id, 'can_share_screen', True, 'screen.granted', 'canShareScreen')

    @action(detail=True, methods=['post'], url_path='revoke-screen/(?P<user_id>[^/.]+)')
    def revoke_screen(self, request, pk=None, user_id=None):
        return self._update_student_permission(pk, user_id, 'can_share_screen', False, 'screen.revoked', 'canShareScreen')

    def _update_student_permission(self, pk, user_id, field, value, private_event, public_field):
        class_instance = self.get_object()
        teacher_error = self._ensure_teacher(class_instance)
        if teacher_error:
            return teacher_error
        updated = ClassEnrollment.objects.filter(class_session=class_instance, student_id=user_id).update(**{field: value})
        if not updated:
            return Response({'error': 'Enrollment not found'}, status=status.HTTP_404_NOT_FOUND)
        publish_to_user(user_id, private_event, {'class_id': str(pk)})
        publish_to_class(str(pk), 'participant.updated', {'user_id': str(user_id), public_field: value})
        signal = mic_granted if value else mic_revoked
        signal.send(sender=ClassEnrollment, class_instance=class_instance, student_id=user_id, granted_by=self.request.user, revoked_by=self.request.user)
        return Response({'ok': True})

    @action(detail=True, methods=['post'], url_path='kick/(?P<user_id>[^/.]+)')
    def kick_user(self, request, pk=None, user_id=None):
        class_instance = self.get_object()
        teacher_error = self._ensure_teacher(class_instance)
        if teacher_error:
            return teacher_error
        if str(class_instance.teacher_id) == str(user_id):
            return Response({'error': 'Teacher cannot be kicked'}, status=status.HTTP_400_BAD_REQUEST)
        reason = request.data.get('reason', '')
        updated = ClassEnrollment.objects.filter(class_session=class_instance, student_id=user_id).update(left_at=timezone.now())
        if not updated:
            return Response({'error': 'Enrollment not found'}, status=status.HTTP_404_NOT_FOUND)
        publish_to_user(user_id, 'kicked', {'class_id': str(pk), 'reason': reason})
        publish_to_class(str(pk), 'participant.left', {'user_id': str(user_id)})
        student_kicked.send(sender=ClassEnrollment, class_instance=class_instance, student_id=user_id, kicked_by=request.user, reason=reason)
        return Response({'ok': True})

    @action(detail=True, methods=['post'], url_path='spotlight/(?P<user_id>[^/.]+)')
    def spotlight_user(self, request, pk=None, user_id=None):
        class_instance = self.get_object()
        teacher_error = self._ensure_teacher(class_instance)
        if teacher_error:
            return teacher_error
        publish_to_class(str(pk), 'spotlight.changed', {'user_id': str(user_id)})
        publish_to_user(user_id, 'spotlight.enabled', {'class_id': str(pk)})
        student_spotlighted.send(sender=OnlineClass, class_instance=class_instance, student_id=user_id, spotlighted_by=request.user)
        return Response({'ok': True})

    @action(detail=True, methods=['post'], url_path='whiteboard/grant/(?P<user_id>[^/.]+)')
    def whiteboard_grant(self, request, pk=None, user_id=None):
        class_instance = self.get_object()
        teacher_error = self._ensure_teacher(class_instance)
        if teacher_error:
            return teacher_error
        publish_to_user(user_id, 'whiteboard.granted', {'class_id': str(pk)})
        publish_to_class(str(pk), 'whiteboard.permission_changed', {'user_id': str(user_id), 'can_draw': True})
        return Response({'ok': True})

    @action(detail=True, methods=['post'], url_path='whiteboard/revoke/(?P<user_id>[^/.]+)')
    def whiteboard_revoke(self, request, pk=None, user_id=None):
        class_instance = self.get_object()
        teacher_error = self._ensure_teacher(class_instance)
        if teacher_error:
            return teacher_error
        publish_to_user(user_id, 'whiteboard.revoked', {'class_id': str(pk)})
        publish_to_class(str(pk), 'whiteboard.permission_changed', {'user_id': str(user_id), 'can_draw': False})
        return Response({'ok': True})

    @action(detail=True, methods=['post'], url_path='whiteboard/clear')
    def whiteboard_clear(self, request, pk=None):
        class_instance = self.get_object()
        teacher_error = self._ensure_teacher(class_instance)
        if teacher_error:
            return teacher_error
        if not clear_class_whiteboard(str(class_instance.id)):
            return Response(
                {'detail': 'Unable to clear whiteboard history. Please retry.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        # Legacy clients also consume this control event.
        publish_to_class(str(class_instance.id), 'whiteboard.cleared', {})
        return Response({'ok': True})
    
    @action(detail=False, methods=['get'], url_path='next')
    def next_class(self, request):
            user = request.user

            if getattr(user, 'role', None) != 'user':
                return Response(
                    {'detail': 'Only students can use this endpoint.'},
                    status=status.HTTP_403_FORBIDDEN,
                )

            now_tehran = timezone.now().astimezone(
                ZoneInfo("Asia/Tehran")
            )

            active_class = (
                OnlineClass.objects
                .filter(
                    booking__student=user,
                    status=OnlineClass.STATUS_ACTIVE,
                )
                .select_related(
                    'teacher',
                    'booking',
                    'booking__availability',
                )
                .first()
            )

            if active_class:
                next_class = active_class
            else:
                next_class = (
                    OnlineClass.objects
                    .filter(
                        booking__student=user,
                        status=OnlineClass.STATUS_SCHEDULED,
                        scheduled_start__gt=now_tehran,
                    )
                    .select_related(
                        'teacher',
                        'booking',
                        'booking__availability',
                    )
                    .order_by('scheduled_start')
                    .first()
                )

            if not next_class:
                return Response(
                    {'detail': 'No upcoming class found.'},
                    status=status.HTTP_404_NOT_FOUND,
                )

            serializer = NextOnlineClassSerializer(
                next_class,
                context={'request': request},
            )

            return Response(serializer.data)

# ========== Internal RTC Events API View ==========
import hashlib
import hmac
import time
from rest_framework.views import APIView
from rest_framework.permissions import AllowAny
from django.conf import settings

class InternalRTCEventAPIView(APIView):
    """
    Internal endpoint for RTC server to notify about participant presence events.
    This endpoint is called by the mediasoup RTC server when participants join/leave.
    """
    permission_classes = [AllowAny]  # Internal endpoint, secured by signature
    
    def verify_signature(self, timestamp, signature, raw_body):
        """Verify HMAC-SHA256 signature from RTC server."""
        secret = getattr(settings, 'INTERNAL_CALLBACK_SECRET', None)
        if not secret:
            logger.warning('INTERNAL_CALLBACK_SECRET not set, signature verification disabled')
            return True  # Allow if no secret configured
        
        # Check timestamp (prevent replay attacks)
        current_time = int(time.time())
        if abs(current_time - int(timestamp)) > 300:  # 5 minutes tolerance
            logger.warning(f'Timestamp expired: {timestamp}, current: {current_time}')
            return False
        
        # Compute expected signature
        message = f'{timestamp}.{raw_body}'
        expected_signature = hmac.new(
            secret.encode('utf-8'),
            message.encode('utf-8'),
            hashlib.sha256
        ).hexdigest()
        
        # Compare signatures
        return hmac.compare_digest(expected_signature, signature)
    
    def post(self, request):
        """Handle RTC presence events."""
        # Get signature headers
        timestamp = request.headers.get('x-internal-timestamp')
        signature = request.headers.get('x-internal-signature')
        
        if not timestamp or not signature:
            logger.warning('Missing signature headers in RTC event request')
            return Response({'error': 'Missing signature headers'}, status=status.HTTP_401_UNAUTHORIZED)
        
        # Verify signature
        raw_body = request.body.decode('utf-8')
        if not self.verify_signature(timestamp, signature, raw_body):
            logger.warning(f'Invalid signature for RTC event: {request.data}')
            return Response({'error': 'Invalid signature'}, status=status.HTTP_401_UNAUTHORIZED)
        
        # Process the event
        data = request.data
        event_type = data.get('event')
        call_id = data.get('call_id')
        room_id = data.get('room_id')
        user_id = data.get('user_id')
        peer_id = data.get('peer_id')
        
        logger.info(f'RTC event received: {event_type} call_id={call_id} room_id={room_id} user_id={user_id} peer_id={peer_id}')
        
        # Handle different event types
        if event_type == 'participant_joined':
            # Participant joined the RTC room
            # You could update database or trigger other actions here
            pass
        elif event_type == 'participant_left':
            # Participant left the RTC room
            pass
        
        # Always return success for now
        return Response({'ok': True, 'received': True})
