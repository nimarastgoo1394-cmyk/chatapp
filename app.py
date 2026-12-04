import eventlet
eventlet.monkey_patch()

import os
from datetime import datetime, timedelta
from flask import Flask, render_template, request, redirect, url_for, flash, jsonify
from flask_login import LoginManager, login_user, login_required, logout_user, current_user
from flask_socketio import SocketIO, emit, join_room
from werkzeug.security import generate_password_hash, check_password_hash
from models import db, User, Friendship, Message

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'dev-secret-change-me')

# Use PostgreSQL on Render, SQLite locally
database_url = os.environ.get('DATABASE_URL', 'sqlite:///chat.db')
if database_url.startswith('postgres://'):
    database_url = database_url.replace('postgres://', 'postgresql://', 1)
app.config['SQLALCHEMY_DATABASE_URI'] = database_url
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db.init_app(app)
socketio = SocketIO(app, cors_allowed_origins="*", async_mode='eventlet')

login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'

# Global dictionary for Rate Limiting (26)
last_message_time = {}

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

# ---------- Auth ----------
@app.route('/')
def index():
    return redirect(url_for('chat') if current_user.is_authenticated else url_for('login'))

@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        email = request.form['email'].strip().lower()
        username = request.form['username'].strip()
        password = request.form['password']

        if User.query.filter_by(email=email).first():
            flash('Email already registered', 'error')
            return redirect(url_for('register'))
        if User.query.filter_by(username=username).first():
            flash('Username taken', 'error')
            return redirect(url_for('register'))

        is_first = User.query.count() == 0
        user = User(
            email=email,
            username=username,
            password_hash=generate_password_hash(password),
            is_admin=is_first
        )
        db.session.add(user)
        db.session.commit()
        flash('Account created! Please log in.', 'success')
        return redirect(url_for('login'))
    return render_template('register.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        email = request.form['email'].strip().lower()
        password = request.form['password']
        user = User.query.filter_by(email=email).first()
        if not user or not check_password_hash(user.password_hash, password):
            flash('Invalid credentials', 'error')
            return redirect(url_for('login'))
        if user.is_banned:
            flash('Your account has been banned', 'error')
            return redirect(url_for('login'))
        login_user(user)
        user.last_seen = datetime.utcnow()
        db.session.commit()
        return redirect(url_for('chat'))
    return render_template('login.html')

@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))

# ---------- Chat ----------
@app.route('/chat')
@login_required
def chat():
    friends = _get_friends()
    pending = _get_pending_requests()
    
    # (10) Online Status: A user is online if last_seen is within 2 minutes
    online_friends = []
    for f in friends:
        if f.last_seen and (datetime.utcnow() - f.last_seen).total_seconds() < 120:
            online_friends.append(f.id)

    return render_template('chat.html', friends=friends, pending=pending, user=current_user, online_friends=online_friends)

@app.route('/api/messages/<int:friend_id>')
@login_required
def get_messages(friend_id):
    msgs = Message.query.filter(
        ((Message.sender_id == current_user.id) & (Message.receiver_id == friend_id)) |
        ((Message.sender_id == friend_id) & (Message.receiver_id == current_user.id))
    ).order_by(Message.timestamp.asc()).limit(200).all()
    
    # Mark incoming as read
    Message.query.filter_by(sender_id=friend_id, receiver_id=current_user.id, is_read=False).update({'is_read': True})
    db.session.commit()
    
    # (4) Notify the other person that their messages were read
    socketio.emit('messages_read', {'reader_id': current_user.id}, room=f'user_{friend_id}')

    return jsonify([{
        'id': m.id,
        'sender_id': m.sender_id,
        'content': m.content,
        'timestamp': m.timestamp.strftime('%H:%M'),
        'mine': m.sender_id == current_user.id,
        'is_read': m.is_read
    } for m in msgs])

# ---------- Friends ----------
@app.route('/api/friend/request', methods=['POST'])
@login_required
def friend_request():
    email = (request.json.get('email') or '').strip().lower()
    target = User.query.filter_by(email=email).first()
    if not target:
        return jsonify({'error': 'No user with that email'}), 404
    if target.id == current_user.id:
        return jsonify({'error': "You can't add yourself"}), 400

    existing = Friendship.query.filter(
        ((Friendship.requester_id == current_user.id) & (Friendship.addressee_id == target.id)) |
        ((Friendship.requester_id == target.id) & (Friendship.addressee_id == current_user.id))
    ).first()
    
    if existing:
        # Auto-accept if they already sent you a request
        if existing.addressee_id == current_user.id and existing.status == 'pending':
            existing.status = 'accepted'
            db.session.commit()
            return jsonify({'ok': True})
        return jsonify({'error': 'Request already exists'}), 400

    fr = Friendship(requester_id=current_user.id, addressee_id=target.id)
    db.session.add(fr)
    db.session.commit()
    return jsonify({'ok': True})

@app.route('/api/friend/respond', methods=['POST'])
@login_required
def friend_respond():
    req_id = request.json.get('id')
    action = request.json.get('action')  # accept / reject
    fr = Friendship.query.get(req_id)
    if not fr or fr.addressee_id != current_user.id:
        return jsonify({'error': 'Invalid request'}), 400
    if action == 'accept':
        fr.status = 'accepted'
    else:
        db.session.delete(fr)
    db.session.commit()
    return jsonify({'ok': True})

def _get_friends():
    accepted = Friendship.query.filter(
        ((Friendship.requester_id == current_user.id) | (Friendship.addressee_id == current_user.id)),
        Friendship.status == 'accepted'
    ).all()
    friend_ids = [f.addressee_id if f.requester_id == current_user.id else f.requester_id for f in accepted]
    return User.query.filter(User.id.in_(friend_ids)).all() if friend_ids else []

def _get_pending_requests():
    return Friendship.query.filter_by(addressee_id=current_user.id, status='pending').all()

# ---------- Admin ----------
@app.route('/admin')
@login_required
def admin():
    if not current_user.is_admin:
        flash('Admin access required', 'error')
        return redirect(url_for('chat'))
    users = User.query.all()
    stats = {
        'users': User.query.count(),
        'messages': Message.query.count(),
        'friendships': Friendship.query.filter_by(status='accepted').count(),
        'pending': Friendship.query.filter_by(status='pending').count(),
    }
    return render_template('admin.html', users=users, stats=stats)

@app.route('/admin/user/<int:uid>/<action>', methods=['POST'])
@login_required
def admin_action(uid, action):
    if not current_user.is_admin:
        return jsonify({'error': 'Forbidden'}), 403
    u = User.query.get_or_404(uid)
    if u.id == current_user.id:
        return jsonify({'error': "Can't modify yourself"}), 400
    if action == 'ban':
        u.is_banned = True
    elif action == 'unban':
        u.is_banned = False
    elif action == 'promote':
        u.is_admin = True
    elif action == 'demote':
        u.is_admin = False
    elif action == 'delete':
        Message.query.filter((Message.sender_id == u.id) | (Message.receiver_id == u.id)).delete()
        Friendship.query.filter((Friendship.requester_id == u.id) | (Friendship.addressee_id == u.id)).delete()
        db.session.delete(u)
    else:
        return jsonify({'error': 'Unknown action'}), 400
    db.session.commit()
    return jsonify({'ok': True})

# ---------- SocketIO ----------
@socketio.on('connect')
def on_connect():
    if current_user.is_authenticated:
        join_room(f'user_{current_user.id}')
        current_user.last_seen = datetime.utcnow()
        db.session.commit()
        # (10) Notify friends that user is online
        socketio.emit('user_status', {'user_id': current_user.id, 'status': 'online'}, broadcast=True)

@socketio.on('disconnect')
def on_disconnect():
    if current_user.is_authenticated:
        current_user.last_seen = datetime.utcnow() - timedelta(minutes=5)
        db.session.commit()
        # (10) Notify friends that user went offline
        socketio.emit('user_status', {'user_id': current_user.id, 'status': 'offline'}, broadcast=True)

# (3) Typing Indicators
@socketio.on('typing')
def handle_typing(data):
    if current_user.is_authenticated:
        receiver_id = data.get('receiver_id')
        emit('user_typing', {'sender_id': current_user.id}, room=f'user_{receiver_id}')

@socketio.on('stop_typing')
def handle_stop_typing(data):
    if current_user.is_authenticated:
        receiver_id = data.get('receiver_id')
        emit('user_stop_typing', {'sender_id': current_user.id}, room=f'user_{receiver_id}')

@socketio.on('send_message')
def handle_send(data):
    if not current_user.is_authenticated:
        return
    receiver_id = data.get('receiver_id')
    content = (data.get('content') or '').strip()
    
    if not content or not receiver_id:
        return
        
    # (26) Rate Limiting: Max 1 message per second per user
    now = datetime.utcnow()
    if current_user.id in last_message_time:
        if (now - last_message_time[current_user.id]).total_seconds() < 1:
            return # Drop message silently to prevent spam
    last_message_time[current_user.id] = now

    friends = _get_friends()
    if not any(f.id == receiver_id for f in friends):
        return

    msg = Message(sender_id=current_user.id, receiver_id=receiver_id, content=content)
    db.session.add(msg)
    db.session.commit()

    payload = {
        'id': msg.id,
        'sender_id': current_user.id,
        'receiver_id': receiver_id,
        'content': content,
        'timestamp': msg.timestamp.strftime('%H:%M'),
        'is_read': False
    }
    emit('new_message', payload, room=f'user_{receiver_id}')
    emit('new_message', payload, room=f'user_{current_user.id}')

# (8) Delete Message & (15) Edit Message
@socketio.on('update_message')
def handle_update_message(data):
    if not current_user.is_authenticated:
        return
    msg_id = data.get('id')
    action = data.get('action') # 'edit' or 'delete'
    
    msg = Message.query.get(msg_id)
    if not msg or msg.sender_id != current_user.id:
        return
        
    if action == 'delete':
        db.session.delete(msg)
        db.session.commit()
        emit('message_deleted', {'id': msg_id}, room=f'user_{msg.receiver_id}')
        emit('message_deleted', {'id': msg_id}, room=f'user_{current_user.id}')
    elif action == 'edit':
        new_content = data.get('content')
        if new_content:
            msg.content = new_content
            db.session.commit()
            payload = {'id': msg_id, 'content': new_content}
            emit('message_edited', payload, room=f'user_{msg.receiver_id}')
            emit('message_edited', payload, room=f'user_{current_user.id}')

# (4) Read Receipts Trigger
@socketio.on('mark_read')
def handle_mark_read(data):
    if current_user.is_authenticated:
        friend_id = data.get('friend_id')
        if friend_id:
            Message.query.filter_by(sender_id=friend_id, receiver_id=current_user.id, is_read=False).update({'is_read': True})
            db.session.commit()
            socketio.emit('messages_read', {'reader_id': current_user.id}, room=f'user_{friend_id}')

# ---------- Init ----------
with app.app_context():
    db.create_all()
    print("DATABASE TABLES CREATED SUCCESSFULLY!")

if __name__ == '__main__':
    socketio.run(app, host='0.0.0.0', port=int(os.environ.get('PORT', 5000)), debug=False)
