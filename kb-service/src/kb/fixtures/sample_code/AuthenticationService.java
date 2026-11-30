package com.example.auth;

import com.example.auth.model.User;
import com.example.auth.jwt.JwtEncoder;

public class AuthenticationService {

    private final UserRepository userRepository;
    private final JwtEncoder jwtEncoder;

    public AuthenticationService(UserRepository userRepository, JwtEncoder jwtEncoder) {
        this.userRepository = userRepository;
        this.jwtEncoder = jwtEncoder;
    }

    public String authenticateUser(String username, String password) {
        User user = userRepository.findByUsername(username);
        if (user == null || !user.checkPassword(password)) {
            throw new AuthenticationException("invalid credentials");
        }
        return jwtEncoder.encode(user);
    }

    public void invalidateSession(String userId) {
        userRepository.clearRefreshToken(userId);
    }
}
